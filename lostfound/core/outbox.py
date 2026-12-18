"""Shared kernel: events (outbox), per-consumer delivery, outgoing messages, alert quota.

Every write here takes the caller's connection, so it joins the caller's transaction.
"""

from datetime import date
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb


def _dumps(obj) -> str:
    import json

    return json.dumps(obj, default=str, ensure_ascii=False)


# Which consumers get which event type. Adding a consumer = one line here.
ROUTES: dict[str, tuple[str, ...]] = {
    "ticket.stored": ("channel",),
    "ticket.released": ("channel",),
    "ticket.created": ("matcher", "channel"),
    "ticket.updated": ("matcher", "channel"),
    "ticket.closed": ("matcher", "channel"),
}

RETRY_DELAYS_S = (60, 300, 1800)  # then 'dead'; the scheduler requeues dead deliveries nightly


async def emit(conn: AsyncConnection, type_: str, entity_id: UUID, version: int, payload: dict | None = None) -> int | None:
    """Write an event and its deliveries. Same (type, entity, version) twice is a no-op."""
    cur = await conn.execute(
        """INSERT INTO events (type, entity_id, version, payload) VALUES (%s, %s, %s, %s)
           ON CONFLICT (type, entity_id, version) DO NOTHING RETURNING id""",
        (type_, entity_id, version, Jsonb(payload or {})),
    )
    row = await cur.fetchone()
    if row is None:
        return None
    for consumer in ROUTES.get(type_, ()):
        await conn.execute(
            "INSERT INTO event_deliveries (event_id, consumer) VALUES (%s, %s)", (row["id"], consumer)
        )
    return row["id"]


async def claim_next(conn: AsyncConnection, consumer: str) -> dict | None:
    """Lock one due delivery for this consumer. Call inside a transaction; finish with done()/fail()."""
    cur = await conn.execute(
        """SELECT d.event_id, d.attempts, e.type, e.entity_id, e.version, e.payload
           FROM event_deliveries d JOIN events e ON e.id = d.event_id
           WHERE d.consumer = %s AND d.status = 'pending' AND d.available_at <= now()
           ORDER BY d.available_at, d.event_id
           LIMIT 1 FOR UPDATE OF d SKIP LOCKED""",
        (consumer,),
    )
    return await cur.fetchone()


async def done(conn: AsyncConnection, event_id: int, consumer: str) -> None:
    await conn.execute(
        "UPDATE event_deliveries SET status='done' WHERE event_id=%s AND consumer=%s", (event_id, consumer)
    )


async def fail(conn: AsyncConnection, event_id: int, consumer: str, attempts: int, error: str) -> None:
    """attempts = value before this failure. Retries 1 min, 5 min, 30 min, then 'dead'."""
    if attempts < len(RETRY_DELAYS_S):
        await conn.execute(
            """UPDATE event_deliveries SET attempts=attempts+1, last_error=%s,
               available_at=now() + make_interval(secs => %s) WHERE event_id=%s AND consumer=%s""",
            (error[:500], RETRY_DELAYS_S[attempts], event_id, consumer),
        )
    else:
        await conn.execute(
            """UPDATE event_deliveries SET status='dead', attempts=attempts+1, last_error=%s
               WHERE event_id=%s AND consumer=%s""",
            (error[:500], event_id, consumer),
        )


async def requeue_dead(conn: AsyncConnection) -> int:
    cur = await conn.execute(
        "UPDATE event_deliveries SET status='pending', attempts=0, available_at=now() WHERE status='dead'"
    )
    return cur.rowcount


async def send_msg(conn: AsyncConnection, to_tg_id: int, template: str, payload: dict, dedupe_key: str) -> bool:
    """Queue a message for the notifier. False when the dedupe key was already used."""
    cur = await conn.execute(
        """INSERT INTO outbox_messages (dedupe_key, to_tg_id, template, payload) VALUES (%s, %s, %s, %s)
           ON CONFLICT (dedupe_key) DO NOTHING""",
        (dedupe_key, to_tg_id, template, Jsonb(payload, dumps=_dumps)),
    )
    return cur.rowcount == 1


async def take_alert_quota(conn: AsyncConnection, ticket_id: UUID, day: date, limit: int) -> bool:
    """Atomically use one match_card slot for this lost ticket today. False when the limit is reached."""
    cur = await conn.execute(
        """INSERT INTO alert_quota (ticket_id, day, sent) VALUES (%s, %s, 1)
           ON CONFLICT (ticket_id, day) DO UPDATE SET sent = alert_quota.sent + 1
           WHERE alert_quota.sent < %s RETURNING sent""",
        (ticket_id, day, limit),
    )
    return await cur.fetchone() is not None
