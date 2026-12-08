from asyncio import Event
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from lostfound.core.outbox import emit


@pytest.mark.parametrize(("hour", "expected"), [(2, "pending"), (14, "dead")])
async def test_scheduler_checks_timeouts_and_requeues_at_night(pool, community, monkeypatch, hour, expected):
    from lostfound.telegram import scheduler

    stop = Event()
    community.timezone = "UTC"
    monkeypatch.setattr(scheduler, "community", lambda: community)
    wall_time = datetime(2026, 12, 8, hour, tzinfo=UTC)

    class Clock:
        @staticmethod
        def now(tz):
            return wall_time.astimezone(tz)

    monkeypatch.setattr(scheduler, "datetime", Clock)
    calls = []

    class Tickets:
        async def run_timeouts(self, now):
            calls.append(now)
            stop.set()
            return 0

    async with pool.connection() as conn:
        await emit(conn, "ticket.created", uuid4(), 1)
        await conn.execute("UPDATE event_deliveries SET status='dead', attempts=4")
    await scheduler.run_scheduler(pool, Tickets(), stop)
    assert calls == [wall_time]
    async with pool.connection() as conn:
        rows = await (await conn.execute("SELECT status, attempts FROM event_deliveries")).fetchall()
    assert rows == [{"status": expected, "attempts": 0 if hour == 2 else 4}] * 2
