"""Hand requests over to the desk once it holds the item."""


from psycopg import AsyncConnection

from ..domain import Ticket
from . import outbox


async def receive(conn: AsyncConnection, found: Ticket) -> None:
    """The desk took the item: open requests get the desk address instead of the finder."""
    rows = await (await conn.execute(
        """UPDATE post_claims SET state='expired' WHERE found_id=%s AND state='pending'
           RETURNING id, claimant_id AS owner""", (found.id,),
    )).fetchall()
    rows += await (await conn.execute(
        """UPDATE matches m SET state='notified', reminded_at=NULL, accepted_at=NULL, updated_at=now()
           FROM tickets l WHERE l.id=m.lost_id AND m.found_id=%s AND m.state IN ('claimed','accepted')
           RETURNING m.id, l.owner_tg_id AS owner""", (found.id,),
    )).fetchall()
    for row in rows:
        # Withdraw queued buttons that would still ask the finder.
        await conn.execute(
            """UPDATE outbox_messages SET status='failed' WHERE status='pending'
               AND template IN ('direct_request','direct_reminder','claim_card','claim_reminder','ask_phone')
               AND coalesce(payload->>'claim_id',payload->>'match_id')=%s""", (str(row["id"]),),
        )
        if row["owner"] is not None:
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
