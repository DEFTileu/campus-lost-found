from datetime import date
from uuid import uuid4

from lostfound.core import outbox


async def test_emit_is_idempotent_and_routes(pool):
    eid = uuid4()
    async with pool.connection() as conn:
        async with conn.transaction():
            first = await outbox.emit(conn, "ticket.created", eid, 1)
            again = await outbox.emit(conn, "ticket.created", eid, 1)
        assert first is not None and again is None
        cur = await conn.execute("SELECT consumer FROM event_deliveries ORDER BY consumer")
        assert [r["consumer"] for r in await cur.fetchall()] == ["channel", "matcher"]


async def test_claim_fail_then_dead(pool):
    async with pool.connection() as conn:
        async with conn.transaction():
            await outbox.emit(conn, "ticket.updated", uuid4(), 2)
        for attempt in range(4):
            async with conn.transaction():
                await conn.execute("UPDATE event_deliveries SET available_at = now()")
                job = await outbox.claim_next(conn, "matcher")
                assert job is not None and job["attempts"] == attempt
                await outbox.fail(conn, job["event_id"], "matcher", job["attempts"], "boom")
        cur = await conn.execute("SELECT status FROM event_deliveries WHERE consumer='matcher'")
        assert (await cur.fetchone())["status"] == "dead"
        async with conn.transaction():
            assert await outbox.requeue_dead(conn) == 1


async def test_send_msg_dedupes_and_quota_limits(pool):
    async with pool.connection() as conn:
        async with conn.transaction():
            assert await outbox.send_msg(conn, 1, "match_card", {"d": date(2026, 1, 2)}, "k1")
            assert not await outbox.send_msg(conn, 1, "match_card", {}, "k1")
            cur = await conn.execute(
                """INSERT INTO tickets (owner_tg_id, source, kind, item, item_category)
                   VALUES (1, 'bot', 'lost', 'hat', 'clothing') RETURNING id"""
            )
            tid = (await cur.fetchone())["id"]
            day = date(2026, 12, 8)
            results = [await outbox.take_alert_quota(conn, tid, day, 2) for _ in range(3)]
        assert results == [True, True, False]
