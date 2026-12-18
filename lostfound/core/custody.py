"""Route requests to the current custodian without disclosing either student's contacts."""

from uuid import UUID

from psycopg import AsyncConnection

from ..domain import Ticket
from . import outbox


async def request(
    conn: AsyncConnection, found: Ticket, claim_id: UUID, direct: bool, admins: set[int],
    *, reminder: bool = False,
) -> None:
    template = "desk_request_reminder" if reminder else "desk_request"
    for recipient in admins:
        await outbox.send_msg(conn, recipient, template, {
            "claim_id": claim_id, "direct": direct, "ticket": found.id.hex[:8],
        }, f"{template}:{claim_id}:{recipient}")


async def receive(conn: AsyncConnection, found: Ticket, admins: set[int]) -> None:
    # Invalidate queued invitations as well as the live buttons on messages already sent.
    rows = await (await conn.execute(
        """SELECT id, true AS direct FROM post_claims
           WHERE found_id=%s AND state='pending' AND found_version=%s
           UNION ALL
           SELECT id, false FROM matches WHERE found_id=%s AND state IN ('claimed','accepted')""",
        (found.id, found.version, found.id),
    )).fetchall()
    await conn.execute(
        """UPDATE matches SET state='claimed', claimed_at=now(), reminded_at=NULL, accepted_at=NULL
           WHERE found_id=%s AND state IN ('claimed','accepted')""", (found.id,),
    )
    await conn.execute(
        """UPDATE post_claims SET created_at=now(), reminded_at=NULL
           WHERE found_id=%s AND state='pending'""", (found.id,),
    )
    for row in rows:
        await conn.execute(
            """UPDATE outbox_messages SET status='failed' WHERE status='pending'
               AND template IN ('direct_request','direct_reminder','claim_card','claim_reminder','ask_phone')
               AND coalesce(payload->>'claim_id',payload->>'match_id')=%s""", (str(row["id"]),),
        )
        await request(conn, found, row["id"], row["direct"], admins)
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
