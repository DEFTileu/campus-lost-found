"""Desk operations, analytics and the action log for community admins."""

from datetime import UTC, datetime

from psycopg_pool import AsyncConnectionPool

# Matches the judge accepted, whether a card was sent (notified) or held back by the daily quota.
_POSITIVE = "('notified','silent','claimed','declined','accepted','connected','returned','expired')"


async def _all(conn, sql: str, params: tuple = ()) -> list[dict]:
    return await (await conn.execute(sql, params)).fetchall()


async def stats(pool: AsyncConnectionPool, days: int = 30) -> dict:
    async with pool.connection() as conn:
        tickets = await _all(conn, "SELECT kind, status, count(*)::int AS n FROM tickets GROUP BY 1, 2")
        categories = await _all(conn, """
            SELECT item_category AS category, kind, count(*)::int AS n FROM tickets
            WHERE status <> 'closed' GROUP BY 1, 2 ORDER BY n DESC""")
        sources = await _all(conn, "SELECT source, count(*)::int AS n FROM tickets GROUP BY 1")
        daily = await _all(conn, """
            SELECT d::date AS day,
                   count(t.id) FILTER (WHERE t.kind = 'lost')::int AS lost,
                   count(t.id) FILTER (WHERE t.kind = 'found')::int AS found
            FROM generate_series(current_date - (%s - 1), current_date, interval '1 day') d
            LEFT JOIN tickets t ON t.created_at::date = d::date
            GROUP BY 1 ORDER BY 1""", (days,))
        matches = await _all(conn, "SELECT state, count(*)::int AS n FROM matches GROUP BY 1")
        funnel = (await _all(conn, f"""
            SELECT count(*) FILTER (WHERE state IN {_POSITIVE})::int AS judged_match,
                   count(*) FILTER (WHERE state IN ('rejected_rule','judged_no'))::int AS rejected,
                   count(*) FILTER (WHERE claimed_at IS NOT NULL)::int AS claimed,
                   count(*) FILTER (WHERE state IN ('connected','returned'))::int AS connected,
                   count(*) FILTER (WHERE state = 'returned')::int AS returned
            FROM matches"""))[0]
        returns = (await _all(conn, """
            SELECT count(*)::int AS n,
                   extract(epoch FROM percentile_cont(0.5) WITHIN GROUP (ORDER BY closed_at - created_at))
                       / 3600 AS median_hours
            FROM tickets WHERE kind='found' AND close_reason = 'returned'"""))[0]
        users = (await _all(conn, """
            SELECT count(*)::int AS total,
                   count(*) FILTER (WHERE NOT bot_reachable)::int AS unreachable,
                   (SELECT count(DISTINCT actor_tg_id)::int FROM audit_log
                    WHERE actor_tg_id IS NOT NULL AND at > now() - interval '7 days') AS active_7d
            FROM users"""))[0]
        messages = await _all(conn, """
            SELECT template, status, count(*)::int AS n FROM outbox_messages GROUP BY 1, 2""")
        queue = await _all(conn, """
            SELECT consumer, status, count(*)::int AS n FROM event_deliveries GROUP BY 1, 2""")
        errors = await _all(conn, """
            SELECT id, at, action, details FROM audit_log
            WHERE action IN ('system.dead', 'system.retry', 'system.channel_manual') ORDER BY id DESC LIMIT 10""")
    cards = sum(r["n"] for r in messages if r.get("template") == "match_card")
    return {
        "tickets": tickets, "categories": categories, "sources": sources, "daily": daily,
        "matches": matches, "funnel": funnel, "returns": returns, "users": users,
        "messages": messages, "queue": queue, "errors": errors,
        # Lower bound of the 70% goal: there is no "not mine" button, so silence is not a miss.
        "claim_rate": round(funnel["claimed"] / cards, 3) if cards else None,
    }


async def logs(
    pool: AsyncConnectionPool, *, before: int | None, limit: int,
    action: str | None, actor_tg_id: int | None,
) -> list[dict]:
    where, params = [], []
    if before is not None:
        where.append("id < %s")
        params.append(before)
    if action:
        where.append("action LIKE %s")  # "ticket" matches ticket.created, ticket.closed, ...
        params.append(action.replace("%", "").replace("_", r"\_") + "%")
    if actor_tg_id is not None:
        where.append("actor_tg_id = %s")
        params.append(actor_tg_id)
    sql = "SELECT id, at, actor_tg_id, action, entity_id, details FROM audit_log"
    if where:
        sql += " WHERE " + " AND ".join(where)
    async with pool.connection() as conn:
        return await _all(conn, sql + " ORDER BY id DESC LIMIT %s", (*params, limit))



async def workspace(pool, section, query, offset, include_closed=False):
    filters = {
        "queue": "(moderation='pending' OR status='stale_check' OR attention IS NOT NULL)",
        "records": "true",
        "desk": "shelf IS NOT NULL",
    }
    async with pool.connection() as conn:
        return await _all(conn, f"""
            SELECT t.id, t.kind, t.item, t.item_category, m.handover, t.place_text, t.created_at, t.status, t.moderation,
                   t.review_reason, t.photo_keys[1] AS cover_key,
                   t.shelf, t.version, t.source, t.channel_message_id, m.attention, m.connected
            FROM tickets t LEFT JOIN LATERAL (
                SELECT count(*) FILTER (WHERE state='connected') AS connected,
                       (array_agg(jsonb_build_object('match_id',id,'handed_at',handed_at,
                           'disputed_at',disputed_at) ORDER BY disputed_at NULLS LAST, handed_at)
                           FILTER (WHERE state='connected' AND handed_at IS NOT NULL))[1] AS handover,
                       max(CASE WHEN disputed_at IS NOT NULL AND state='connected' THEN 'disputed'
                                WHEN handed_at < now()-interval '48 hours' AND state='connected'
                                 THEN 'receipt'
                                WHEN state='claimed' AND claimed_at < now()-interval '48 hours'
                                 THEN 'claimed' END) AS attention
                FROM (
                    SELECT id,state,handed_at,disputed_at,claimed_at FROM matches WHERE found_id=t.id
                    UNION ALL
                    SELECT id,state,handed_at,disputed_at,created_at FROM post_claims
                    WHERE found_id=t.id AND match_id IS NULL AND state='connected'
                      AND (found_version=t.version OR handed_at IS NOT NULL)
                ) AS requests
            ) m ON true
            WHERE (status <> 'closed' OR %s) AND {filters[section]}
              AND strpos(lower(concat_ws(' ', t.item, t.place_text, t.shelf,
                         left(t.id::text,8))), lower(%s)) > 0
            ORDER BY (moderation='pending') DESC, t.created_at DESC, t.id
            LIMIT 41 OFFSET %s""", (section == "records" and include_closed, query.strip().lstrip("#"), offset))


async def manage(pool, actor, ticket_id, command, admins=None):
    from . import custody, outbox
    from .service import (
        Conflict,
        _as_actor,
        _close_tickets,
        _get_match,
        _get_ticket,
        _lock_lifecycle,
        confirm_return,
        record_handoff,
    )

    async with pool.connection() as conn, conn.transaction():
        await _lock_lifecycle(conn)
        await _as_actor(conn, actor)
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                           (f"channel:{ticket_id}",))
        ticket = await _get_ticket(conn, ticket_id)
        action = command.action
        reason = action
        if ticket.version != command.version or (
            ticket.status == "closed" and action in ("receive", "release", "resolve")
        ):
            raise Conflict("Refresh this ticket.")
        if action == "resolve":
            if not command.match_id or not command.resolution or not command.handed_at:
                raise Conflict("Select a handover.")
            direct = await (await conn.execute(
                "SELECT * FROM post_claims WHERE id=%s AND match_id IS NULL FOR UPDATE", (command.match_id,),
            )).fetchone()
            if direct:
                pair, found = direct, await _get_ticket(conn, direct["found_id"])
            else:
                pair, _, found = await _get_match(conn, command.match_id)
            if (found.id != ticket_id or pair["state"] != "connected"
                    or pair["handed_at"] != command.handed_at
                    or pair["disputed_at"] != command.disputed_at):
                raise Conflict("Refresh this handover.")
            reason = command.resolution
            if direct and reason == "returned":
                await _close_tickets(conn, [ticket_id], "returned", datetime.now(UTC))
            elif direct:
                await conn.execute("UPDATE post_claims SET handed_at=NULL, disputed_at=NULL WHERE id=%s",
                                   (pair["id"],))
            elif reason == "returned":
                await confirm_return(conn, pair, datetime.now(UTC))
            else:
                await conn.execute("""UPDATE matches SET handed_at=NULL, disputed_at=NULL,
                    updated_at=now() WHERE id=%s""", (pair["id"],))
        elif action in ("receive", "release"):
            if ticket.kind != "found" or ticket.shelf != command.previous_shelf:
                raise Conflict("Refresh custody.")
            pairs = await _all(conn, """SELECT id,lost_id,handed_at,NULL::bigint AS claimant_id FROM matches
                WHERE found_id=%s AND state='connected'
                UNION ALL SELECT id,NULL,handed_at,claimant_id FROM post_claims
                WHERE found_id=%s AND match_id IS NULL AND state='connected'
                  AND (found_version=%s OR handed_at IS NOT NULL)""", (ticket_id, ticket_id, ticket.version))
            if any(p["handed_at"] for p in pairs):
                raise Conflict("Already handed over.")
            if action == "receive":
                reason = shelf = command.shelf.strip()
                if ticket.shelf or not shelf:
                    raise Conflict("Enter a storage location.")
                await custody.receive(conn, ticket, admins or {actor.tg_id})
            elif not ticket.shelf or len(pairs) > 1:
                raise Conflict("Refresh custody.")
            elif not pairs:
                reason = command.reason.strip()
                if not reason:
                    raise Conflict("Enter a reason for walk-in release.")
                shelf = None
            elif pairs[0]["claimant_id"] is not None:
                if pairs[0]["claimant_id"] == actor.tg_id:
                    raise Conflict("Cannot issue to yourself.")
                await custody.handoff(conn, pairs[0], ticket)
                shelf = None
            else:
                pair = pairs[0]
                lost = await _get_ticket(conn, pair["lost_id"])
                if lost.owner_tg_id == actor.tg_id:
                    raise Conflict("Cannot issue to yourself.")
                await record_handoff(conn, pair["id"], lost)
                shelf = None
            await conn.execute("""UPDATE tickets SET shelf=%s, status='open', stale_since=NULL,
                last_confirmed_at=now(), updated_at=now() WHERE id=%s""", (shelf, ticket_id))
            if ticket.channel_message_id and (action == "receive" or pairs):
                event = "ticket.stored" if action == "receive" else "ticket.released"
                await outbox.emit(conn, event, ticket_id, ticket.version)
            if action == "release" and not pairs:
                await _close_tickets(conn, [ticket_id], "returned", datetime.now(UTC))
        else:
            if ticket.moderation == action or (action == "visible" and ticket.item_category == "id_card"):
                raise Conflict("Invalid moderation action.")
            await conn.execute("""UPDATE tickets SET moderation=%s, version=version+1,
                updated_at=now() WHERE id=%s""", (action, ticket_id))
            await outbox.emit(conn, "ticket.updated", ticket_id, ticket.version + 1)
        await conn.execute("""INSERT INTO audit_log(actor_tg_id,action,entity_id,details)
            VALUES(lf_actor(),%s,%s,jsonb_build_object('reason',%s::text))""",
            ("admin." + action, command.match_id if action == "resolve" else ticket_id, reason))


async def broadcast(pool, actor, command, channel):
    from .service import Conflict, _as_actor

    if not command.text.strip() or (command.target == "channel" and not channel):
        raise Conflict("Missing destination or text.")
    async with pool.connection() as conn, conn.transaction():
        await _as_actor(conn, actor)
        saved = await conn.execute("""INSERT INTO broadcasts (id,actor,target) VALUES(%s,%s,%s)
            ON CONFLICT DO NOTHING""", (command.id, actor.tg_id, command.target))
        if not saved.rowcount:
            return {"queued": 0, "duplicate": True}
        if command.target == "channel":
            from .outbox import send_msg
            destination = int(channel) if channel.lstrip("-").isdigit() else channel
            await send_msg(conn, 0, "broadcast", {"text": command.text, "channel": destination},
                           f"broadcast:{command.id}:channel")
            total = 1
        else:
            sent = await conn.execute("""INSERT INTO outbox_messages
                (dedupe_key,to_tg_id,template,payload,available_at)
                SELECT %s || tg_id::text,tg_id,'broadcast',jsonb_build_object('text',%s::text),
                       now() + ((row_number() OVER (ORDER BY tg_id)-1)/25) * interval '1 second'
                FROM users WHERE bot_reachable AND tg_id>0""", (f"broadcast:{command.id}:", command.text))
            total = sent.rowcount
        await conn.execute("""INSERT INTO audit_log(actor_tg_id,action,entity_id,details)
            VALUES(lf_actor(),'admin.broadcast',%s,jsonb_build_object('target',%s::text,'count',%s::int))""",
            (command.id, command.target, total))
        return {"queued": total}
