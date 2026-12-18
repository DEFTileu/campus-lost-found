import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from lostfound.config import Settings
from lostfound.core import admin
from lostfound.core.api import DeskCommand
from lostfound.core.service import Conflict, Forbidden, make_ticket_service
from lostfound.domain import Actor
from tests.core.test_service import create, insert_pair, messages, posted_find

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
async def test_custody_routes_requests_to_staff_only(tickets, pool, direct, first):
    found = await posted_find(tickets, finder)
    if first:
        await receive(pool, found)
    if direct:
        await tickets.claim_post(owner, found.id)
        respond = tickets.respond_post_claim
    else:
        lost = await create(tickets, owner)
        match = await insert_pair(pool, lost, found)
        await tickets.claim_match(owner, match)
        respond = tickets.respond_claim
    if not first:
        await receive(pool, found)
    requests = [m for m in await messages(pool) if m["template"] == "desk_request"]
    assert [r["to_tg_id"] for r in requests] == [staff.tg_id]
    claim = requests[0]["payload"]["claim_id"]
    with pytest.raises((Conflict, Forbidden)):
        await respond(finder, claim, True)
    with pytest.raises(Forbidden):
        await tickets.answer_desk_claim(owner, claim, direct, True)
    await tickets.answer_desk_claim(staff, claim, direct, True)
    assert (await messages(pool))[-1]["template"] == "desk_ready"
    assert not any(m["template"] in ("contacts", "direct_contact") for m in await messages(pool))
    await release(pool, found)
    assert (await messages(pool))[-1]["to_tg_id"] == owner.tg_id
    if direct:
        await tickets.finish_post_claim(owner, claim, "received")
    else:
        await tickets.close_ticket(owner, lost.id, "returned")
    assert (await tickets.get_ticket(found.id)).close_reason == "returned"


async def test_direct_handoff_requires_both_participants(tickets, pool):
    found = await posted_find(tickets, finder)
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


async def test_staff_reminders_do_not_go_to_finder(tickets, pool):
    found = await posted_find(tickets, finder)
    await receive(pool, found)
    await tickets.claim_post(owner, found.id)
    await tickets.run_timeouts(datetime.now(UTC) + timedelta(hours=49))
    assert [m["to_tg_id"] for m in await messages(pool) if m["template"].startswith("desk_request")] == [103, 103]


async def test_found_reply_reaches_selected_loss_before_worker(tickets, pool):
    lost = await create(tickets, owner)
    await tickets.set_channel_message(lost.id, 92)
    from tests.core.test_service import draft_for

    draft = draft_for(finder, "found", reply_to_lost_id=lost.id)
    found = await create(tickets, finder, draft)
    [notice] = await messages(pool)
    assert notice["template"] == "match_card" and notice["to_tg_id"] == owner.tg_id
    assert (await tickets.my_tickets(owner)).matches[0][0].found_id == found.id


@pytest.mark.parametrize("dispute", [False, True])
async def test_direct_return_timer_and_dispute(tickets, pool, dispute):
    found = await posted_find(tickets, finder)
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


async def test_desk_refusal_and_withdrawn_buttons(tickets, pool):
    found = await posted_find(tickets, finder)
    await tickets.claim_post(owner, found.id)
    await receive(pool, found)
    async with pool.connection() as conn:
        pending = await (await conn.execute(
            "SELECT template FROM outbox_messages WHERE status='pending'",
        )).fetchall()
    assert {row["template"] for row in pending} == {"desk_stored", "desk_request"}
    claim = (await messages(pool))[0]["payload"]["claim_id"]
    await tickets.answer_desk_claim(staff, claim, True, False)
    assert (await messages(pool))[-1]["template"] == "desk_declined"
    with pytest.raises(Conflict):
        await tickets.answer_desk_claim(staff, claim, True, True)
    assert (await tickets.get_ticket(found.id)).shelf == "D4"
