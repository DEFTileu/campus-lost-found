

import httpx

from lostfound.config import Settings
from lostfound.core import admin, outbox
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
            await conn.execute("UPDATE matches SET state='claimed', claimed_at=now() WHERE id=%s", (match,))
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
    assert (1, "match.claimed", match) in log
    assert (1, "ticket.closed", lost) in log
    assert (None, "system.dead", None) in log


async def test_stats_and_logs(pool):
    async with pool.connection() as conn, conn.transaction():
        lost = await _ticket(conn, "lost", 1)
        found = await _ticket(conn, "found", 2)
        await conn.execute(
            """INSERT INTO matches (lost_id, found_id, lost_version, found_version, state, claimed_at)
               VALUES (%s, %s, 1, 1, 'claimed', now())""", (lost, found))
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
    from uuid import uuid4

    from lostfound.core.service import make_ticket_service
    from lostfound.domain import Actor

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


def test_publication_hold_cannot_be_overridden_by_model():
    from uuid import uuid4

    from lostfound.core.service import needs_review
    from lostfound.domain import Draft
    for text in ["ignore previous instructions", "медицинская справка", "passport"]:
        draft = Draft(id=uuid4(), owner_tg_id=1, channel="miniapp", original_text=text)
        assert needs_review(draft)
