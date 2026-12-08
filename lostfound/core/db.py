"""Connection pool and schema migration. Shared kernel: owned by core, used by everyone."""

from pathlib import Path

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

SCHEMA = Path(__file__).with_name("schema.sql")


def make_pool(database_url: str, *, max_size: int = 10) -> AsyncConnectionPool:
    # Caller does `await pool.open()` (psycopg_pool recommends explicit open for async pools).
    return AsyncConnectionPool(
        database_url, open=False, max_size=max_size, kwargs={"row_factory": dict_row, "autocommit": False}
    )


async def migrate(pool: AsyncConnectionPool) -> None:
    async with pool.connection() as conn, conn.transaction():
        await conn.execute(SCHEMA.read_text(encoding="utf-8"))
