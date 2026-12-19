import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from lostfound.config import Settings
from lostfound.core import admin
from lostfound.core.api import DeskCommand
from lostfound.core.service import Conflict, Forbidden, make_ticket_service
from lostfound.domain import Actor
from tests.core.test_service import ask_first, create, draft_for, insert_pair, messages, posted_find

finder = Actor(tg_id=101, username="test_finder")
owner = Actor(tg_id=102, username="test_owner")
staff = Actor(tg_id=103)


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
    await ask_first(pool, found)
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
        assert state == "pending"
        sent = [(m["template"], m["to_tg_id"]) for m in await messages(pool)]
        assert ("desk_ready", owner.tg_id) in sent and ("desk_stored", finder.tg_id) in sent
    # At the desk nobody approves: a press returns the desk state, the finder and staff get nothing.
    before = len(await messages(pool))
    again = await (tickets.claim_post(owner, found.id) if direct else tickets.claim_match(owner, match))
    assert again == "desk"
    assert len(await messages(pool)) == before
    assert not any(m["to_tg_id"] == staff.tg_id for m in await messages(pool))
    assert not any(m["template"] in ("contacts", "direct_contact") for m in await messages(pool))
    await admin.manage(pool, staff, found.id, DeskCommand(
        action="release", previous_shelf="D4", version=1, reason="owner named the marks",
    ))
    assert (await tickets.get_ticket(found.id)).close_reason == "returned"


async def test_direct_handoff_requires_both_participants(tickets, pool):
    found = await posted_find(tickets, finder)
    await ask_first(pool, found)
    await tickets.claim_post(owner, found.id)
    claim = (await messages(pool))[0]["payload"]["claim_id"]
    await tickets.respond_post_claim(finder, claim, True)
    with pytest.raises(Conflict):
        await tickets.finish_post_claim(owner, claim, "received")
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
    await ask_first(pool, found)
    lost = await create(tickets, owner)
    match = await insert_pair(pool, lost, found)
    a, b = tickets.claim_post(owner, found.id), tickets.claim_match(owner, match)
    if order == "concurrent":
        await asyncio.gather(a, b)
    else:
        for step in ([a, b] if order == "channel" else [b, a]):
            await step
    [request] = await messages(pool)
    if request["template"] == "direct_request":
        await tickets.respond_post_claim(finder, request["payload"]["claim_id"], True)
    else:
        await tickets.respond_claim(finder, match, True)
    assert len(await messages(pool)) == 3
    with pytest.raises(Conflict):
        await tickets.close_ticket(owner, lost.id, "returned")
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
    await ask_first(pool, found)
    await tickets.claim_post(owner, found.id)
    claim = (await messages(pool))[0]["payload"]["claim_id"]
    await tickets.respond_post_claim(finder, claim, True)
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


async def test_receipt_withdraws_queued_finder_buttons(tickets, pool):
    found = await posted_find(tickets, finder)
    await ask_first(pool, found)
    await tickets.claim_post(owner, found.id)
    await receive(pool, found)
    async with pool.connection() as conn:
        pending = await (await conn.execute(
            "SELECT template FROM outbox_messages WHERE status='pending'",
        )).fetchall()
    assert {row["template"] for row in pending} == {"desk_stored", "desk_ready"}
    assert (await tickets.get_ticket(found.id)).shelf == "D4"
