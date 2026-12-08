from pgvector import Vector
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from lostfound.contracts import LLMClient
from lostfound.domain import Ticket


def embedding_text(ticket: Ticket) -> str:
    return f"{ticket.normalized_description or ticket.item}\n{ticket.photo_description or ''}"


async def write_vector(
    conn: AsyncConnection, ticket: Ticket, model: str, embedding: list[float],
) -> None:
    await conn.execute(
        """INSERT INTO ticket_vectors (ticket_id, version, model, embedding)
           VALUES (%s, %s, %s, %s::vector)
           ON CONFLICT (ticket_id) DO UPDATE
           SET version=excluded.version, model=excluded.model, embedding=excluded.embedding""",
        (ticket.id, ticket.version, model, Vector(embedding).to_text()),
    )


async def reindex(pool: AsyncConnectionPool, llm: LLMClient) -> int:
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT * FROM tickets WHERE status <> 'closed' ORDER BY id")
        tickets = [Ticket.model_validate(row) for row in await cur.fetchall()]

    count = 0
    model = llm.embed_model
    for ticket in tickets:
        [embedding] = await llm.embed([embedding_text(ticket)])
        async with pool.connection() as conn, conn.transaction():
            current = await conn.execute(
                """SELECT id FROM tickets WHERE id=%s AND version=%s AND status <> 'closed'
                   FOR NO KEY UPDATE""",
                (ticket.id, ticket.version),
            )
            if await current.fetchone() is not None:
                await write_vector(conn, ticket, model, embedding)
                count += 1
    return count
