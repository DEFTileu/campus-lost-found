import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from lostfound.config import Settings
from lostfound.core.db import migrate
from lostfound.core.service import Conflict, Forbidden, LimitExceeded, make_ticket_service
from lostfound.domain import Actor, Draft, DraftFields


@pytest.fixture
def service(pool, community):
    return make_ticket_service(pool, community, Settings(app_secret="test-secret"))


def draft_for(actor, kind="lost", item="wool hat", **updates):
    return Draft(
        id=uuid4(), owner_tg_id=actor.tg_id, channel="miniapp",
        fields=DraftFields(kind=kind, item=item, item_category="clothing"), **updates,
    )


async def create(service, actor, draft=None):
    saved, token = await service.save_draft(draft or draft_for(actor))
    return await service.create_ticket(actor, saved.id, saved.version, token)


async def edit(service, actor, ticket, **changes):
    saved, token = await service.save_draft(
        draft_for(actor, kind=ticket.kind, item=ticket.item, ticket_id=ticket.id, **changes),
    )
    edited = await service.edit_ticket(actor, saved.id, saved.version, token)
    assert await service.edit_ticket(actor, saved.id, saved.version, token) == edited
    return edited


async def insert_pair(pool, lost, found, state="notified"):
    async with pool.connection() as conn:
        row = await (await conn.execute(
            """INSERT INTO matches (lost_id, found_id, lost_version, found_version, state)
               VALUES (%s, %s, %s, %s, %s) RETURNING id""",
            (lost.id, found.id, lost.version, found.version, state),
        )).fetchone()
        return row["id"]


async def match_state(pool, match_id):
    async with pool.connection() as conn:
        row = await (await conn.execute(
            "SELECT state FROM matches WHERE id=%s", (match_id,),
        )).fetchone()
        return row["state"]


async def messages(pool):
    async with pool.connection() as conn:
        return await (await conn.execute(
            "SELECT template, to_tg_id, payload FROM outbox_messages ORDER BY id",
        )).fetchall()


async def events(pool, ticket):
    async with pool.connection() as conn:
        rows = await (await conn.execute(
            "SELECT type, version FROM events WHERE entity_id=%s ORDER BY id", (ticket.id,),
        )).fetchall()
        return [(r["type"], r["version"]) for r in rows]


async def test_draft_owner_token_version_and_concurrent_commit(service, pool):
    owner, stranger = Actor(tg_id=10), Actor(tg_id=20)
    draft = draft_for(owner, photo_keys=["a" * 32])
    first, old_token = await service.save_draft(draft)
    saved, token = await service.save_draft(first.model_copy(update={"original_text": "Blue hat"}))
    assert saved.version == first.version + 1
    assert await service.get_draft(draft.id) == saved
    with pytest.raises(Forbidden, match="belongs"):
        await service.create_ticket(stranger, saved.id, saved.version, token)
    with pytest.raises(Forbidden, match="belongs"):
        await service.save_draft(saved.model_copy(update={"owner_tg_id": stranger.tg_id}))
    with pytest.raises(Conflict, match="changed"):
        await service.create_ticket(owner, first.id, first.version, old_token)
    with pytest.raises(Forbidden, match="token"):
        await service.create_ticket(owner, saved.id, saved.version, old_token)
    first_ticket, second_ticket = await asyncio.gather(*(
        service.create_ticket(owner, saved.id, saved.version, token) for _ in range(2)
    ))
    assert first_ticket == second_ticket
    assert first_ticket.original_text == "Blue hat"
    assert first_ticket.norm_status == "pending"
    assert first_ticket.photo_status == "pending"
    assert await events(pool, first_ticket) == [("ticket.created", 1)]


async def test_expired_draft_is_hidden(service, pool):
    actor = Actor(tg_id=1)
    draft, token = await service.save_draft(draft_for(actor))
    async with pool.connection() as conn:
        await conn.execute("UPDATE drafts SET expires_at=now() - interval '1 second'")
    assert await service.get_draft(draft.id) is None
    with pytest.raises(LookupError, match="expired"):
        await service.create_ticket(actor, draft.id, draft.version, token)


async def test_concurrent_open_limit_and_cooldown(service, pool):
    owner = Actor(tg_id=10)
    hat = await create(service, owner)
    for i in range(3):
        await create(service, owner, draft_for(owner, item=f"jacket {i}"))
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE tickets SET status='stale_check', stale_since=now() WHERE id=%s", (hat.id,),
        )
    attempts = await asyncio.gather(
        create(service, owner, draft_for(owner, item="scarf")),
        create(service, owner, draft_for(owner, item="gloves")),
        return_exceptions=True,
    )
    assert sum(isinstance(outcome, LimitExceeded) for outcome in attempts) == 1
    assert len((await service.my_tickets(owner)).tickets) == 5
    await service.close_ticket(owner, hat.id, "owner_closed")
    with pytest.raises(LimitExceeded, match="cooldown"):
        await create(service, owner, draft_for(owner, item="  Wool    HAT "))
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE tickets SET closed_at=now() - interval '25 hours' WHERE id=%s", (hat.id,),
        )
    assert (await create(service, owner)).id != hat.id


async def test_channel_deduplication_and_public_cards(service, pool):
    owner = Actor(tg_id=10, username="lost")
    draft = draft_for(
        owner, kind="found", photo_keys=["a" * 32],
        normalized_description="Blue wool hat", photo_description="Blue knitted material",
    )
    ticket = await service.ingest_channel_ticket(draft, "-100123456:42")
    assert ticket.source == "channel"
    assert ticket.owner_tg_id is None
    assert ticket.channel_message_id == 42
    assert ticket.norm_status == ticket.photo_status == "ok"
    assert await service.ingest_channel_ticket(draft, "-100123456:42") is None
    assert await events(pool, ticket) == [("ticket.created", 1)]
    await service.set_channel_message(ticket.id, 43)
    cards = await service.feed("found", None, 3)
    assert len(cards) == 1
    assert cards[0].has_photo and cards[0].channel_message_id == 43
    assert cards[0].photo_keys == ["a" * 32]  # already public in the channel post
    assert not cards[0].model_dump().keys() & {"owner_tg_id", "phone"}
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE tickets SET place_text='north gate @lf_fixture', original_text='call +7 701 123 45 67'"
            " WHERE id=%s", (ticket.id,),
        )
    card = (await service.feed("found", None, 3))[0]
    assert card.place_text == "north gate" and "@" not in card.original_text and "701" not in card.original_text
    assert await service.feed("found", None, 3, "lf_fixture") == []
    assert await service.feed("found", None, 3, "NORTH") == [card]
    assert await service.feed("lost", None, 3) == []
    assert await service.feed(None, ticket.created_at, 3) == []
    lost = await create(service, owner)
    match = await insert_pair(pool, lost, ticket)
    with pytest.raises(Conflict, match="claims"):
        await service.claim_match(owner, match)
    assert (await service.my_tickets(owner)).matches[0][1].ticket_id == ticket.id
    await service.mark_unreachable(owner.tg_id)
    await service.upsert_user(owner)
    async with pool.connection() as conn:
        user = await (await conn.execute(
            "SELECT * FROM users WHERE tg_id=%s", (owner.tg_id,),
        )).fetchone()
    assert user["username"] == "lost" and not user["bot_reachable"]
    private = await create(service, Actor(tg_id=11), draft_for(
        Actor(tg_id=11), kind="found", item="scarf", photo_keys=["b" * 32], photo_description="Scarf",
    ))
    card = next(c for c in await service.feed("found", None, 5) if c.ticket_id == private.id)
    assert card.has_photo and card.photo_keys == []  # the student kept it out of the channel
    archived = await service.ingest_channel_ticket(
        draft_for(owner, kind="found", item="phone", photo_keys=["c" * 32], photo_description="Phone"), "archive:7",
    )
    card = next(c for c in await service.feed("found", None, 5) if c.ticket_id == archived.id)
    assert card.channel_message_id is None and card.photo_keys == ["c" * 32]  # came from a public channel


@pytest.mark.parametrize("initial", ["notified", "silent"])
async def test_claim_permissions_contacts_and_return_closes_both(service, pool, initial):
    loser = Actor(tg_id=10, username="lost")
    finder, stranger = Actor(tg_id=20), Actor(tg_id=30)
    lost = await create(service, loser)
    found = await create(service, finder, draft_for(finder, kind="found"))
    unrelated = await create(service, stranger)
    match = await insert_pair(pool, lost, found, initial)
    competing = await insert_pair(pool, unrelated, found)
    with pytest.raises(Forbidden):
        await service.claim_match(stranger, match)
    with pytest.raises(Forbidden):
        await service.close_ticket(stranger, found.id, "returned")
    with pytest.raises(Forbidden):
        await service.close_ticket(loser, lost.id, "expired")
    for _ in range(2):
        assert await service.claim_match(loser, match) == "accepted"  # the finder has no username yet
    assert (await service.my_tickets(finder)).incoming_claims[0][1].ticket_id == lost.id
    with pytest.raises(Forbidden):
        await service.share_contact(finder, match, "+77770000000", loser.tg_id)
    with pytest.raises(Forbidden):
        await service.share_contact(stranger, match, "+77770000000", stranger.tg_id)
    assert (await service.my_tickets(loser)).matches[0][0].contact is None
    assert (await service.my_tickets(finder)).incoming_claims[0][0].contact is None
    # Telegram contact updates have no match id.
    await service.share_contact(finder, None, "+77770000000", finder.tg_id)
    assert await match_state(pool, match) == "connected"
    rows = await messages(pool)
    assert [(r["template"], r["to_tg_id"]) for r in rows] == [
        ("ask_phone", finder.tg_id),
        ("contacts", loser.tg_id), ("contacts", finder.tg_id),
    ]
    assert rows[1]["payload"]["phone"] == "+77770000000"
    assert rows[2]["payload"]["username"] == "lost"
    assert rows[1]["payload"]["item"] == rows[2]["payload"]["item"] == "wool hat"
    assert (await service.my_tickets(loser)).matches[0][0].contact == "+77770000000"
    assert (await service.my_tickets(finder)).incoming_claims[0][0].contact == "@lost"
    assert all(not m.contact for m, _ in (await service.my_tickets(stranger)).matches)
    assert await service.close_ticket(finder, lost.id, "returned") == []
    assert await service.close_ticket(finder, found.id, "returned") == []
    assert await match_state(pool, match) == "connected"
    assert len([m for m in await messages(pool) if m["template"] == "confirm_receipt"]) == 1
    closed = await service.close_ticket(loser, lost.id, "returned")
    assert {t.id for t in closed} == {lost.id, found.id}
    assert all(t.status == "closed" and t.close_reason == "returned" for t in closed)
    assert await match_state(pool, match) == "returned"
    assert await service.close_ticket(finder, lost.id, "returned") == []
    assert (await service.my_tickets(loser)).matches[0][0].contact is None
    assert await match_state(pool, competing) == "void"
    assert (await service.get_ticket(unrelated.id)).status == "open"
    for ticket in closed:
        assert await events(pool, ticket) == [("ticket.created", 1), ("ticket.closed", 1)]


async def test_edit_keeps_a_claim_that_waits_for_a_phone_number(service, pool):
    loser, finder = Actor(tg_id=10, username="lost"), Actor(tg_id=20)
    lost = await create(service, loser)
    found = await create(service, finder, draft_for(finder, kind="found"))
    match = await insert_pair(pool, lost, found)
    await service.claim_match(loser, match)
    with pytest.raises(Forbidden):
        await edit(service, loser, found, original_text="Unauthorized")
    updated = await edit(service, finder, found, original_text="Found near a window")
    assert updated.version == found.version + 1
    assert await events(pool, found) == [("ticket.created", 1), ("ticket.updated", 2)]
    await service.share_contact(finder, match, "+77770000000", finder.tg_id)
    assert await match_state(pool, match) == "connected"


async def test_stale_yes_no_and_expiry(service, pool):
    owner = Actor(tg_id=1)
    first, second, third = [await create(service, owner) for _ in range(3)]
    now = datetime.now(UTC)
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE tickets SET last_confirmed_at=%s", (now - timedelta(days=30),),
        )
    assert await service.run_timeouts(now) == 3
    assert await service.run_timeouts(now) == 0
    assert await service.feed(None, None, 10) == []
    assert len([msg for msg in await messages(pool) if msg["template"] == "still_looking"]) == 3
    with pytest.raises(Forbidden):
        await service.answer_still_looking(Actor(tg_id=2), first.id, True)
    reaffirmed = await service.answer_still_looking(owner, first.id, True)
    assert reaffirmed.status == "open"
    assert reaffirmed.last_confirmed_at >= now
    assert (await service.answer_still_looking(owner, second.id, False)).close_reason == "owner_closed"
    deadline = now + timedelta(days=3)
    assert await service.run_timeouts(deadline) == 1
    assert await service.run_timeouts(deadline) == 0
    assert (await service.get_ticket(third.id)).close_reason == "expired"


async def test_usernames_connect_immediately_and_system_expiry_voids(service, pool):
    loser, finder = Actor(tg_id=10, username="lost"), Actor(tg_id=20, username="found")
    lost = await create(service, loser)
    found = await create(service, finder, draft_for(finder, kind="found"))
    match = await insert_pair(pool, lost, found)
    for _ in range(2):
        assert await service.claim_match(loser, match) == "connected"
    to_owner, to_finder = await messages(pool)
    assert to_owner["template"] == to_finder["template"] == "contacts"
    assert (to_owner["to_tg_id"], to_owner["payload"]["username"]) == (loser.tg_id, "found")
    assert (to_finder["to_tg_id"], to_finder["payload"]["username"]) == (finder.tg_id, "lost")
    assert (await service.close_ticket(None, found.id, "expired"))[0].close_reason == "expired"
    assert await match_state(pool, match) == "void"


async def test_student_language_follows_the_latest_request(service):
    actor = Actor(tg_id=77)
    assert await service.student_language(actor.tg_id) is None
    await service.save_draft(draft_for(actor, original_lang="ru"))
    assert await service.student_language(actor.tg_id) == "ru"
    await service.save_draft(draft_for(actor, original_lang="kk"))
    assert await service.student_language(actor.tg_id) == "kk"


async def test_ticket_keeps_the_review_reason(service):
    actor = Actor(tg_id=78)
    held = await create(service, actor, draft_for(actor, original_text="Нашёл студенческий билет"))
    assert (held.moderation, held.review_reason) == ("pending", "document")
    agent = draft_for(actor, item="umbrella", needs_review=True, review_reason="photo_private")
    assert (await create(service, actor, agent)).review_reason == "photo_private"
    assert (await create(service, actor, draft_for(actor, item="blue umbrella"))).review_reason is None


async def posted_find(service, finder):
    found = await create(service, finder, draft_for(finder, "found"))
    await service.set_channel_message(found.id, 73)
    return found


async def test_direct_claim_gives_both_sides_contacts_at_once(service, pool):
    finder, owner = Actor(tg_id=51, username="finder_example"), Actor(tg_id=52)
    found = await posted_find(service, finder)
    states = await asyncio.gather(*(service.claim_post(owner, found.id) for _ in range(2)))
    assert states == ["connected", "connected"]
    to_owner, to_finder = await messages(pool)
    assert to_owner["template"] == to_finder["template"] == "direct_contact"
    assert (to_owner["to_tg_id"], to_owner["payload"]) == (
        owner.tg_id, {"item": "wool hat", "username": finder.username, "role": "received",
                      "claim_id": to_finder["payload"]["claim_id"]},
    )
    assert to_finder["to_tg_id"] == finder.tg_id and to_finder["payload"]["tg_id"] == owner.tg_id
    assert to_finder["payload"]["claim_id"]
    assert not (await service.my_tickets(owner)).tickets
    async with pool.connection() as conn:
        assert not await (await conn.execute("SELECT 1 FROM drafts WHERE owner_tg_id=52")).fetchone()
        assert not await (await conn.execute("SELECT 1 FROM matches")).fetchone()
    assert (await service.get_ticket(found.id)).status == "open"


async def test_claims_left_from_the_approval_rules_can_be_made_again(service, pool):
    """migrate() frees a match that waited for the finder; a waiting channel request connects on the next tap."""
    owner, finder = Actor(tg_id=53, username="lost"), Actor(tg_id=54, username="found")
    found = await posted_find(service, finder)
    waiting = await insert_pair(pool, await create(service, owner), found, "claimed")
    refused = await insert_pair(pool, await create(service, Actor(tg_id=55)), found, "declined")
    async with pool.connection() as conn:
        await conn.execute("INSERT INTO users(tg_id) VALUES (56)")
        await conn.execute("INSERT INTO post_claims(found_id,found_version,claimant_id) VALUES (%s,1,56)", (found.id,))
    for _ in range(2):
        await migrate(pool)
    assert await match_state(pool, refused) == "void"
    assert await service.claim_match(owner, waiting) == "connected"
    assert await service.claim_post(Actor(tg_id=56), found.id) == "connected"
    assert [m["template"] for m in await messages(pool)] == ["contacts"] * 2 + ["direct_contact"] * 2


async def test_direct_claim_requires_someone_elses_published_find(service, pool):
    finder, owner = Actor(tg_id=56), Actor(tg_id=57)
    found = await posted_find(service, finder)
    private = await create(service, owner, draft_for(owner, "found"))
    lost = await create(service, finder, draft_for(finder, "lost", item="belt"))
    await service.set_channel_message(lost.id, 74)
    with pytest.raises(Forbidden):
        await service.claim_post(finder, found.id)
    for actor, ticket in [(finder, private), (owner, lost)]:
        with pytest.raises(Conflict):
            await service.claim_post(actor, ticket.id)
    assert not await messages(pool)
