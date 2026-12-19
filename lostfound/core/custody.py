"""Hand requests over to the desk once it holds the item."""


from psycopg import AsyncConnection

from ..domain import Ticket
from . import outbox


async def receive(conn: AsyncConnection, found: Ticket) -> None:
    """The desk took the item: everyone who claimed it gets the desk address."""
    # Withdraw queued buttons that would still ask for a phone number.
    await conn.execute(
        """UPDATE outbox_messages SET status='failed' WHERE status='pending' AND template='ask_phone'
           AND payload->>'match_id' IN (SELECT id::text FROM matches WHERE found_id=%s AND state='accepted')""",
        (found.id,),
    )
    rows = await (await conn.execute(
        """SELECT m.id, l.owner_tg_id AS owner FROM matches m JOIN tickets l ON l.id=m.lost_id
           WHERE m.found_id=%s AND m.state IN ('accepted','connected') AND l.owner_tg_id IS NOT NULL
           UNION ALL SELECT id, claimant_id FROM post_claims
           WHERE found_id=%s AND match_id IS NULL AND state='connected'""", (found.id, found.id),
    )).fetchall()
    await conn.execute(
        "UPDATE matches SET state='notified', updated_at=now() WHERE found_id=%s AND state='accepted'", (found.id,),
    )
    for row in rows:
        await outbox.send_msg(conn, row["owner"], "desk_ready", {"ticket": found.id.hex[:8]},
                              f"desk_ready:{row['id']}")
    if found.owner_tg_id is not None:
        await outbox.send_msg(conn, found.owner_tg_id, "desk_stored",
                              {"ticket": found.id.hex[:8]}, f"stored:{found.id}:{found.version}")


async def handoff(conn: AsyncConnection, claim: dict, found: Ticket) -> None:
    if claim["handed_at"]:
        return
    row = await (await conn.execute(
        """UPDATE post_claims SET handed_at=clock_timestamp() WHERE id=%s
           RETURNING handed_at""", (claim["id"],),
    )).fetchone()
    await conn.execute(
        """UPDATE tickets SET status='open', stale_since=NULL, last_confirmed_at=now()
           WHERE id=%s AND status='stale_check'""", (found.id,),
    )
    await outbox.send_msg(conn, claim["claimant_id"], "direct_receipt",
                          {"claim_id": claim["id"], "ticket": found.id.hex[:8]},
                          f"direct_receipt:{claim['id']}:{row['handed_at'].isoformat()}")
    await conn.execute(
        "INSERT INTO audit_log(actor_tg_id,action,entity_id) VALUES(lf_actor(),'post.handed',%s)",
        (claim["id"],),
    )
