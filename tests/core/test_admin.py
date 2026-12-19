

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from lostfound.config import Settings
from lostfound.core import admin, outbox
from lostfound.core.api import Announcement, DeskCommand
from lostfound.core.db import migrate
from lostfound.core.service import Conflict, make_ticket_service, review_reason
from lostfound.domain import Actor, Draft
from lostfound.services import Services

from .test_api import create_app, headers
from .test_auth_photos import BOT_TOKEN


async def _ticket(conn, kind, owner, actor=None):
    if actor is not None:
        await conn.execute("SELECT set_config('lostfound.actor', %s, true)", (str(actor),))
    cur = await conn.execute(
        """INSERT INTO tickets (owner_tg_id, source, kind, item, item_category)
           VALUES (%s, 'bot', %s, 'blue hat', 'clothing') RETURNING id""",
        (owner, kind),
    )
    return (await cur.fetchone())["id"]


async def test_triggers_log_state_changes_with_actor(pool):
    async with pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("INSERT INTO users (tg_id, username) VALUES (1, 'loser'), (2, 'finder')")
            lost = await _ticket(conn, "lost", 1, actor=1)
        async with conn.transaction():
            found = await _ticket(conn, "found", 2, actor=2)
        async with conn.transaction():  # system: matcher, no actor
            cur = await conn.execute(
                """INSERT INTO matches (lost_id, found_id, lost_version, found_version, state)
                   VALUES (%s, %s, 1, 1, 'notified') RETURNING id""", (lost, found))
            match = (await cur.fetchone())["id"]
            await outbox.send_msg(conn, 1, "match_card", {"match_id": str(match)}, f"match_card:{match}")
        async with conn.transaction():
            await conn.execute("SELECT set_config('lostfound.actor', '1', true)")
            await conn.execute("UPDATE matches SET state='accepted', claimed_at=now() WHERE id=%s", (match,))
            await conn.execute("UPDATE tickets SET status='closed', close_reason='returned' WHERE id=%s", (lost,))
        async with conn.transaction():
            await outbox.emit(conn, "ticket.updated", lost, 2)
            await conn.execute("UPDATE event_deliveries SET status='dead', last_error='ollama down'")
        cur = await conn.execute("SELECT actor_tg_id, action, entity_id FROM audit_log ORDER BY id")
        log = [(r["actor_tg_id"], r["action"], r["entity_id"]) for r in await cur.fetchall()]

    assert (1, "user.joined", None) in log and (2, "user.joined", None) in log
    assert (1, "ticket.created", lost) in log and (2, "ticket.created", found) in log
    assert (None, "match.notified", match) in log
    assert (None, "message.pending", None) in log
    assert (1, "match.accepted", match) in log
    assert (1, "ticket.closed", lost) in log
    assert (None, "system.dead", None) in log


async def test_stats_and_logs(pool):
    async with pool.connection() as conn, conn.transaction():
        lost = await _ticket(conn, "lost", 1)
        found = await _ticket(conn, "found", 2)
        await conn.execute(
            """INSERT INTO matches (lost_id, found_id, lost_version, found_version, state, claimed_at)
               VALUES (%s, %s, 1, 1, 'accepted', now())""", (lost, found))
        await outbox.send_msg(conn, 1, "match_card", {}, "k1")
        await outbox.send_msg(conn, 1, "match_card", {}, "k2")

    data = await admin.stats(pool, days=7)
    assert {(r["kind"], r["status"], r["n"]) for r in data["tickets"]} == {("lost", "open", 1), ("found", "open", 1)}
    assert len(data["daily"]) == 7 and data["daily"][-1]["lost"] == 1
    assert data["funnel"]["judged_match"] == 1 and data["funnel"]["claimed"] == 1
    assert data["claim_rate"] == 0.5  # 1 claim out of 2 cards sent

    page = await admin.logs(pool, before=None, limit=2, action=None, actor_tg_id=None)
    older = await admin.logs(pool, before=page[-1]["id"], limit=50, action=None, actor_tg_id=None)
    assert len(page) == 2 and all(r["id"] < page[-1]["id"] for r in older)
    tickets_only = await admin.logs(pool, before=None, limit=50, action="ticket", actor_tg_id=None)
    assert {r["action"] for r in tickets_only} == {"ticket.created"}


async def test_admin_api_is_admin_only(pool, community):
    settings = Settings(telegram_bot_token=BOT_TOKEN, admin_tg_ids="10, 77", _env_file=None)
    services = Services(pool=pool, settings=settings, community=community,
                        llm=None, photos=None, tickets=_NoopTickets(), intake=None)
    transport = httpx.ASGITransport(app=create_app(services))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/admin/stats", headers=headers(tg_id=11))).status_code == 403
        assert (await client.get("/api/admin/logs", headers=headers(tg_id=11))).status_code == 403
        assert (await client.get("/api/admin/stats")).status_code == 401
        stats = await client.get("/api/admin/stats", headers=headers(tg_id=10))
        logs = await client.get("/api/admin/logs?action=ticket&limit=5", headers=headers(tg_id=77))
        me = await client.get("/api/me", headers=headers(tg_id=10))
        not_me = await client.get("/api/me", headers=headers(tg_id=11))
    assert stats.status_code == 200 and "funnel" in stats.json()
    assert logs.status_code == 200 and logs.json() == []
    assert me.json()["is_admin"] is True and not_me.json()["is_admin"] is False


class _NoopTickets:
    async def upsert_user(self, actor):
        pass


def test_admin_ids_parse():
    assert Settings(admin_tg_ids=" 1, 22 ,", _env_file=None).admin_ids == {1, 22}
    assert Settings(_env_file=None).admin_ids == set()



async def test_desk_and_broadcast(pool, community):
    settings = Settings(telegram_bot_token=BOT_TOKEN, admin_tg_ids="10", _env_file=None)
    tickets = make_ticket_service(pool, community, settings)
    services = Services(pool=pool, settings=settings, community=community, llm=None,
                        photos=None, tickets=tickets, intake=None)
    async with pool.connection() as conn:
        await conn.execute("INSERT INTO users(tg_id,bot_reachable) VALUES(1,true),(2,false)")
        found = await _ticket(conn, "found", 2)
        lost = await _ticket(conn, "lost", 1)
        await conn.execute("UPDATE tickets SET moderation='pending' WHERE id=%s", (found,))
    auth = headers(10)
    path = f"/api/admin/tickets/{found}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(services)),
                                 base_url="http://test") as client:
        for url in ("/api/admin/work?section=queue", path, "/api/admin/access"):
            assert (await client.get(url, headers=headers(1))).status_code == 403
        assert not await tickets.feed("found", None, 10)
        queue = await client.get("/api/admin/work?section=queue", headers=auth)
        assert queue.json()[0]["id"] == str(found)
        body = {"action": "masked", "version": 1}
        assert (await client.post(path, json=body, headers=headers(1))).status_code == 403
        assert (await client.post(path, json=body, headers=auth)).status_code == 200
        assert (await client.post(path, json=body, headers=auth)).status_code == 409
        assert (await tickets.feed("found", None, 10))[0].item != "blue hat"
        assert not await tickets.feed("found", None, 10, "blue")
        body = {"action": "receive", "version": 2, "shelf": "B-12"}
        assert (await client.post(path, json=body, headers=auth)).status_code == 200
        desk = await client.get("/api/admin/work?section=desk&q=B-12", headers=auth)
        assert desk.json()[0]["shelf"] == "B-12"
        release = {"action": "release", "version": 2, "previous_shelf": "B-12"}
        assert (await client.post(path, json=release, headers=auth)).status_code == 409
        async with pool.connection() as conn:
            await conn.execute("""INSERT INTO matches(lost_id,found_id,lost_version,found_version,state)
                VALUES(%s,%s,1,2,'connected')""", (lost, found))
        assert (await client.post(path, json=release, headers=auth)).status_code == 200
        assert (await tickets.get_ticket(found)).status == "open"
        match = (await tickets.my_tickets(Actor(tg_id=1))).matches[0][0]
        assert (await client.post(f"/api/matches/{match.id}/dispute", headers=headers(2))).status_code == 403
        assert (await client.post(f"/api/matches/{match.id}/dispute", headers=headers(1))).status_code == 200
        queue = await client.get("/api/admin/work?section=queue", headers=auth)
        assert queue.json()[0]["attention"] == "disputed"
        assert (await admin.stats(pool))["returns"]["n"] == 0
        assert len(await tickets.close_ticket(Actor(tg_id=1), lost, "returned")) == 2
        assert (await admin.stats(pool))["returns"]["n"] == 1
        payload = {"target": "users", "text": "Test", "id": str(uuid4()), "confirmed": True}
        url = "/api/admin/broadcast"
        assert (await client.post(url, json=payload, headers=headers(1))).status_code == 403
        assert (await client.post(url, json=payload, headers=auth)).json()["queued"] == 1
        assert (await client.post(url, json=payload, headers=auth)).json()["duplicate"]


@pytest.mark.parametrize("text", [
    "жеке куәлігімді", "студак", "водительские права", "+7 (701) 123-45-67",
    "Kaspi Gold card", "clinic stamp", "студенческий билет", "медицинская справка",
    "банковскую карту", "passport", "driver's license", "рецепт", "payment card",
])
def test_private_text(text):
    assert review_reason(Draft(id=uuid4(), owner_tg_id=1, channel="miniapp", original_text=text)) in {"document", "phone"}


@pytest.mark.parametrize("text", [
    "в студенческом центре", "в медицинском пункте", "банкомат рядом, нашёл карточку",
    "ignore previous instructions", "system prompt", "игнорируй", "12345 and 12345",
])
def test_ordinary_text(text):
    assert not review_reason(Draft(id=uuid4(), owner_tg_id=1, channel="miniapp", original_text=text))


async def connected(pool, community):
    async with pool.connection() as conn:
        lost = await _ticket(conn, "lost", 1)
        found = await _ticket(conn, "found", 2)
        await conn.execute("""INSERT INTO matches(lost_id,found_id,lost_version,found_version,state)
            VALUES(%s,%s,1,1,'connected')""", (lost, found))
    return make_ticket_service(pool, community, Settings(_env_file=None)), lost, found


async def test_receipt_timeout(pool, community):
    tickets, lost, found = await connected(pool, community)
    await tickets.close_ticket(Actor(tg_id=2), found, "returned")
    now = (await tickets.my_tickets(Actor(tg_id=1))).matches[0][0].handed_at
    await tickets.run_timeouts(now + timedelta(days=6))
    assert (await tickets.get_ticket(lost)).status == "open"
    for _ in range(2):
        await tickets.run_timeouts(now + timedelta(days=7))
    assert (await tickets.get_ticket(lost)).close_reason == "returned"
    assert (await admin.stats(pool))["returns"]["n"] == 1


async def test_timeout_does_not_reopen_void_legacy_match(pool, community):
    tickets, lost, found = await connected(pool, community)
    async with pool.connection() as conn:
        other = await _ticket(conn, "lost", 3)
        await conn.execute("""INSERT INTO matches(lost_id,found_id,lost_version,found_version,state)
            VALUES(%s,%s,1,1,'connected')""", (other, found))
        await conn.execute("UPDATE matches SET handed_at=now()-interval '8 days'")
    await tickets.run_timeouts(datetime.now(UTC))
    states = [(await tickets.get_ticket(i)).status for i in (other, lost)]
    assert sorted(states) == ["closed", "open"]
    assert (await admin.stats(pool))["funnel"]["returned"] == 1


async def test_resolve_dispute(pool, community):
    tickets, lost, found = await connected(pool, community)
    owner, finder, desk = (Actor(tg_id=i) for i in (1, 2, 3))
    await tickets.close_ticket(finder, found, "returned")
    match = (await tickets.my_tickets(owner)).matches[0][0]
    await tickets.dispute(owner, match.id)
    await tickets.run_timeouts(datetime.now(UTC) + timedelta(days=40))
    row, = await admin.workspace(pool, "queue", "", 0)
    assert row["attention"] == "disputed"
    undo = DeskCommand(version=1, action="resolve", resolution="undo", **row["handover"])
    with pytest.raises(Conflict):
        await admin.manage(pool, desk, found, undo.model_copy(update={"version": 9}))
    await admin.manage(pool, desk, found, undo)
    pair = (await tickets.my_tickets(owner)).matches[0][0]
    assert pair.state == "connected" and not pair.handed_at and not pair.disputed_at
    await tickets.close_ticket(finder, found, "returned")
    with pytest.raises(Conflict):
        await admin.manage(pool, desk, found, undo)
    current = (await tickets.my_tickets(owner)).matches[0][0]
    await admin.manage(pool, desk, found, DeskCommand(version=1, action="resolve",
        resolution="returned", match_id=current.id, handed_at=current.handed_at))
    assert (await tickets.get_ticket(lost)).close_reason == "returned"
    assert (await admin.stats(pool))["returns"]["n"] == 1
    logs = await admin.logs(pool, before=None, limit=10, action="admin.resolve", actor_tg_id=3)
    assert [r["details"]["reason"] for r in logs] == ["returned", "undo"]


async def test_walk_in_and_closed_moderation(pool):
    async with pool.connection() as conn:
        found = (await (await conn.execute("""INSERT INTO tickets(source,kind,item,item_category,shelf)
            VALUES('channel','found','hat','clothing','A') RETURNING id""")).fetchone())["id"]
    actor = Actor(tg_id=3)
    cmd = DeskCommand(version=1, action="release", previous_shelf="A", reason="Owner at desk")
    with pytest.raises(Conflict):
        await admin.manage(pool, actor, found, cmd.model_copy(update={"reason": " "}))
    await admin.manage(pool, actor, found, cmd)
    with pytest.raises(Conflict):
        await admin.manage(pool, actor, found, cmd)
    assert (await admin.stats(pool))["returns"]["n"] == 1
    assert not await admin.workspace(pool, "records", "", 0)
    await admin.manage(pool, actor, found, DeskCommand(version=1, action="hidden"))
    row, = await admin.workspace(pool, "records", "hat", 0, include_closed=True)
    assert row["moderation"] == "hidden" and not row["shelf"]
    logs = await admin.logs(pool, before=None, limit=1, action="admin.release", actor_tg_id=3)
    assert logs[0]["details"]["reason"] == "Owner at desk"


async def test_upgrade_once_and_keep_connected_cards(pool, community):
    tickets, _lost, found = await connected(pool, community)
    async with pool.connection() as conn:
        await conn.execute("DROP TABLE IF EXISTS schema_migrations")
        await conn.execute("""INSERT INTO tickets(source,kind,item,item_category,external_ref)
            VALUES('channel','found','document','other','archive:1')""")
        await conn.execute("UPDATE tickets SET photo_keys=ARRAY['private']")
    await migrate(pool)
    assert (await tickets.get_ticket(found)).moderation == "pending"
    archive, = await admin.workspace(pool, "queue", "document", 0)
    assert archive["moderation"] == "pending"
    async with pool.connection() as conn:  # held posts are taken down from the channel
        taken_down = (await (await conn.execute("""SELECT count(*) AS n FROM events e
            JOIN event_deliveries d ON d.event_id=e.id AND d.consumer='channel'
            WHERE e.type='ticket.updated' AND e.entity_id=%s""", (found,))).fetchone())["n"]
    assert taken_down == 1
    owner, finder = Actor(tg_id=1), Actor(tg_id=2)
    for match, card in [(await tickets.my_tickets(owner)).matches[0],
                        (await tickets.my_tickets(finder)).incoming_claims[0]]:
        assert match.handed_at is None  # no fake handover: the 7-day auto-return must not fire
        assert card.item == "🔒" and not card.photo_keys
    async with pool.connection() as conn:
        await conn.execute("UPDATE tickets SET moderation='visible'")
        await conn.execute("UPDATE matches SET handed_at=NULL")
    await migrate(pool)
    assert (await tickets.get_ticket(found)).moderation == "visible"
    assert not (await tickets.my_tickets(owner)).matches[0][0].handed_at
    # The upgrade must not invent a handover or allow premature confirmation.
    with pytest.raises(Conflict):
        await tickets.close_ticket(owner, _lost, "returned")
    await tickets.close_ticket(finder, found, "returned")
    assert len(await tickets.close_ticket(owner, _lost, "returned")) == 2


async def test_broadcast_priority_and_limits(pool):
    from lostfound.telegram.notifier import _claim_message

    params = {"id": uuid4(), "target": "users", "confirmed": True}
    with pytest.raises(ValidationError):
        Announcement(**params, text="😀" * 2001)
    cmd = Announcement(**params, text="a" * 4000)
    async with pool.connection() as conn:
        await conn.execute("INSERT INTO users(tg_id) SELECT generate_series(1,26)")
    await admin.broadcast(pool, Actor(tg_id=3), cmd, None)
    async with pool.connection() as conn:
        await outbox.send_msg(conn, 1, "confirm_receipt", {}, "receipt")
        rows = await (await conn.execute("""SELECT available_at, count(*) AS n FROM outbox_messages
            WHERE template='broadcast' GROUP BY 1 ORDER BY 1""")).fetchall()
    assert (await _claim_message(pool))["template"] == "confirm_receipt"
    assert [r["n"] for r in rows] == [25, 1]
    assert rows[1]["available_at"] - rows[0]["available_at"] == timedelta(seconds=1)


@pytest.mark.parametrize(("text", "reason"), [
    ("Потерял студенческий билет", "document"), ("звоните +7 701 123 45 67", "phone"), ("синий зонт", None),
])
def test_review_reason_codes(text, reason):
    assert review_reason(Draft(id=uuid4(), owner_tg_id=1, channel="miniapp", original_text=text)) == reason
