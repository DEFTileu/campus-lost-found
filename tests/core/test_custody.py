import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from lostfound.config import Settings
from lostfound.core import admin
from lostfound.core.api import DeskCommand
from lostfound.core.service import Conflict, FinderFirst, Forbidden, make_ticket_service
from lostfound.domain import Actor
from tests.core.test_service import create, draft_for, insert_pair, messages, posted_find

finder = Actor(tg_id=101, username="test_finder")
owner = Actor(tg_id=102, username="test_owner")
staff = Actor(tg_id=103)
rival = Actor(tg_id=104, username="test_rival")


@pytest.fixture
def tickets(pool, community):
    return make_ticket_service(pool, community, Settings(admin_tg_ids="103", _env_file=None))


async def receive(pool, found):
    await admin.manage(pool, staff, found.id, DeskCommand(action="receive", shelf="D4", version=1))


async def release(pool, found):
    await admin.manage(pool, staff, found.id, DeskCommand(action="release", previous_shelf="D4", version=1))


@pytest.mark.parametrize("direct", [True, False])
@pytest.mark.parametrize("first", [True, False])
async def test_desk_item_answers_with_the_address(tickets, pool, direct, first):
    found = await posted_find(tickets, finder)
    if first:
        await receive(pool, found)
    if direct:
        state = await tickets.claim_post(owner, found.id)
    else:
        lost = await create(tickets, owner)
        match = await insert_pair(pool, lost, found)
        state = await tickets.claim_match(owner, match)
    if not first:
        await receive(pool, found)
        assert state == "connected"
        sent = [(m["template"], m["to_tg_id"]) for m in await messages(pool)]
        assert ("desk_ready", owner.tg_id) in sent and ("desk_stored", finder.tg_id) in sent
    # At the desk a press returns the desk state, the finder and staff get nothing.
    before = len(await messages(pool))
    again = await (tickets.claim_post(owner, found.id) if direct else tickets.claim_match(owner, match))
    assert again == "desk"
    assert len(await messages(pool)) == before
    assert not any(m["to_tg_id"] == staff.tg_id for m in await messages(pool))
    shared = [m for m in await messages(pool) if m["template"] in ("contacts", "direct_contact")]
    assert len(shared) == (0 if first else 2)
    if not first:
        return  # one connected claim: staff hand the item to that person, see the handover tests
    await admin.manage(pool, staff, found.id, DeskCommand(
        action="release", previous_shelf="D4", version=1, reason="owner named the marks",
    ))
    assert (await tickets.get_ticket(found.id)).close_reason == "returned"


@pytest.mark.parametrize("direct", [True, False])
async def test_owner_confirms_alone(tickets, pool, direct):
    found, lost = await posted_find(tickets, finder), await create(tickets, owner)
    if direct:
        await tickets.claim_post(owner, found.id)
    else:
        await tickets.claim_match(owner, await insert_pair(pool, lost, found))
    contacts = await messages(pool)
    assert [(m["to_tg_id"], m["payload"]["role"]) for m in contacts] == [
        (owner.tg_id, "received"), (finder.tg_id, "handed"),
    ]
    if direct:
        claim = contacts[0]["payload"]["claim_id"]
        with pytest.raises(Conflict):  # nothing to dispute before the finder marks the handover
            await tickets.finish_post_claim(owner, claim, "dispute")
        assert [r.action for r in (await tickets.my_tickets(owner)).direct_returns] == ["received"]
        await tickets.finish_post_claim(owner, claim, "received")
    else:
        match = contacts[0]["payload"]["match_id"]
        with pytest.raises(Forbidden):
            await tickets.finish_match(staff, match)
        assert (await tickets.my_tickets(owner)).matches[0][0].can_receive
        assert {t.id for t in await tickets.finish_match(owner, match)} == {lost.id, found.id}
    assert (await tickets.get_ticket(found.id)).close_reason == "returned"


@pytest.mark.parametrize("direct", [True, False])
async def test_one_of_several_claimants_waits_for_the_finder(tickets, pool, direct):
    found, lost = await posted_find(tickets, finder), await create(tickets, owner)
    match = await insert_pair(pool, lost, found)
    await tickets.claim_match(owner, match)
    if direct:
        await tickets.claim_post(staff, found.id)
        claim = (await messages(pool))[-1]["payload"]["claim_id"]
        with pytest.raises(FinderFirst):
            await tickets.finish_post_claim(staff, claim, "received")
    else:
        other = await insert_pair(pool, await create(tickets, rival), found)
        await tickets.claim_match(rival, other)
        with pytest.raises(FinderFirst):
            await tickets.finish_match(rival, other)
    assert not (await tickets.my_tickets(owner)).matches[0][0].can_receive
    with pytest.raises(FinderFirst):
        await tickets.finish_match(owner, match)
    assert (await tickets.get_ticket(found.id)).status == "open"
    assert await tickets.finish_match(finder, match) == []  # the finder names the recipient
    assert (await tickets.my_tickets(owner)).matches[0][0].can_receive
    assert len(await tickets.finish_match(owner, match)) == 2


async def test_owner_cannot_confirm_an_item_at_the_desk(tickets, pool):
    found, lost = await posted_find(tickets, finder), await create(tickets, owner)
    match = await insert_pair(pool, lost, found)
    await tickets.claim_match(owner, match)
    await receive(pool, found)
    assert not (await tickets.my_tickets(owner)).matches[0][0].can_receive
    with pytest.raises(Conflict):
        await tickets.finish_match(owner, match)


async def test_direct_handoff_then_receipt(tickets, pool):
    found = await posted_find(tickets, finder)
    await tickets.claim_post(owner, found.id)
    claim = (await messages(pool))[1]["payload"]["claim_id"]
    with pytest.raises(Forbidden):
        await tickets.finish_post_claim(owner, claim, "handed")
    await asyncio.gather(*(tickets.finish_post_claim(finder, claim, "handed") for _ in range(2)))
    assert [m["template"] for m in await messages(pool)].count("direct_receipt") == 1
    with pytest.raises(Forbidden):
        await tickets.finish_post_claim(finder, claim, "received")
    await tickets.finish_post_claim(owner, claim, "received")
    assert (await admin.stats(pool))["returns"]["n"] == 1


@pytest.mark.parametrize("order", ["channel", "match", "concurrent"])
async def test_one_dialog_per_person_and_find(tickets, pool, order):
    found = await posted_find(tickets, finder)
    lost = await create(tickets, owner)
    match = await insert_pair(pool, lost, found)
    a, b = tickets.claim_post(owner, found.id), tickets.claim_match(owner, match)
    if order == "concurrent":
        await asyncio.gather(a, b)
    else:
        for step in ([a, b] if order == "channel" else [b, a]):
            await step
    assert len(await messages(pool)) == 2  # one exchange of contacts, whichever button came first
    await tickets.close_ticket(finder, found.id, "returned")
    assert len(await tickets.close_ticket(owner, lost.id, "returned")) == 2


async def test_desk_claims_wait_for_nobody(tickets, pool):
    found = await posted_find(tickets, finder)
    await receive(pool, found)
    await tickets.claim_post(owner, found.id)
    await tickets.run_timeouts(datetime.now(UTC) + timedelta(hours=49))
    assert [m["template"] for m in await messages(pool)] == ["desk_stored"]


async def test_found_reply_reaches_selected_loss_before_worker(tickets, pool):
    lost = await create(tickets, owner)
    await tickets.set_channel_message(lost.id, 92)

    draft = draft_for(finder, "found", reply_to_lost_id=lost.id)
    found = await create(tickets, finder, draft)
    [notice] = await messages(pool)
    assert notice["template"] == "match_card" and notice["to_tg_id"] == owner.tg_id
    assert (await tickets.my_tickets(owner)).matches[0][0].found_id == found.id


@pytest.mark.parametrize("dispute", [False, True])
async def test_direct_return_timer_and_dispute(tickets, pool, dispute):
    found = await posted_find(tickets, finder)
    await tickets.claim_post(owner, found.id)
    claim = (await messages(pool))[1]["payload"]["claim_id"]
    await tickets.finish_post_claim(finder, claim, "handed")
    if dispute:
        await tickets.finish_post_claim(owner, claim, "dispute")
    await tickets.run_timeouts(datetime.now(UTC) + timedelta(days=40))
    if dispute:
        assert (await tickets.get_ticket(found.id)).status == "open"
        [row] = await admin.workspace(pool, "queue", "", 0)
        assert row["attention"] == "disputed"
        await admin.manage(pool, staff, found.id, DeskCommand(
            version=1, action="resolve", resolution="returned", **row["handover"],
        ))
    assert (await tickets.get_ticket(found.id)).close_reason == "returned"


async def test_receipt_withdraws_the_phone_question(tickets, pool):
    silent = Actor(tg_id=104)
    found = await create(tickets, silent, draft_for(silent, "found"))
    match = await insert_pair(pool, await create(tickets, owner), found)
    assert await tickets.claim_match(owner, match) == "accepted"
    await receive(pool, found)
    async with pool.connection() as conn:
        pending = await (await conn.execute(
            "SELECT template FROM outbox_messages WHERE status='pending'",
        )).fetchall()
    assert {row["template"] for row in pending} == {"desk_stored", "desk_ready"}
    assert (await tickets.get_ticket(found.id)).shelf == "D4"


async def test_desk_releases_an_item_that_several_people_claimed(tickets, pool):
    found = await posted_find(tickets, finder)
    for tg_id in (105, 106):
        assert await tickets.claim_post(Actor(tg_id=tg_id), found.id) == "connected"
    await receive(pool, found)
    assert [m["to_tg_id"] for m in await messages(pool) if m["template"] == "desk_ready"] == [105, 106]
    with pytest.raises(Conflict):
        await release(pool, found)  # staff must write down whom they gave it to
    await admin.manage(pool, staff, found.id, DeskCommand(
        action="release", previous_shelf="D4", version=1, reason="owner named the marks",
    ))
    assert (await tickets.get_ticket(found.id)).close_reason == "returned"
