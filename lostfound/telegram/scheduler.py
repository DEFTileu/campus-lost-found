import asyncio
import logging
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from psycopg_pool import AsyncConnectionPool

from lostfound.config import community
from lostfound.contracts import TicketService
from lostfound.core import outbox

log = logging.getLogger(__name__)


async def wait_for_stop(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except TimeoutError:
        pass


async def run_scheduler(
    pool: AsyncConnectionPool, tickets: TicketService, stop: asyncio.Event,
) -> None:
    timezone = ZoneInfo(community().timezone)
    last_requeue = None
    while not stop.is_set():
        now = datetime.now(UTC)
        local = now.astimezone(timezone)
        try:
            await tickets.run_timeouts(now)
            if local.hour < 5 and local.date() != last_requeue:
                async with pool.connection() as conn, conn.transaction():
                    await outbox.requeue_dead(conn)
                last_requeue = local.date()
        except Exception:
            log.exception("Scheduled Telegram maintenance failed")
        await wait_for_stop(stop, 60)
