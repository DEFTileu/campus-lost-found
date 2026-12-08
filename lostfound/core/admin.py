"""Read-only analytics and the action log for community admins."""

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
            FROM tickets WHERE close_reason = 'returned'"""))[0]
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
            WHERE action IN ('system.dead', 'system.retry') ORDER BY id DESC LIMIT 10""")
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

