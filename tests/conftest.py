"""Shared fixtures. DB tests need TEST_DATABASE_URL pointing at a Postgres with pgvector, e.g.
docker run -d -p 55432:5432 -e POSTGRES_PASSWORD=pg pgvector/pgvector:pg17
TEST_DATABASE_URL=postgresql://postgres:pg@localhost:55432/postgres"""

import os

import pytest

from lostfound.config import Community, load_community
from lostfound.core.db import make_pool, migrate

DB_URL = os.getenv("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")


@pytest.fixture
async def pool():
    if not DB_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    p = make_pool(DB_URL, max_size=4)
    await p.open()
    async with p.connection() as conn:
        await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        await conn.commit()
    await migrate(p)
    yield p
    await p.close()


@pytest.fixture
def community() -> Community:
    from pathlib import Path

    return load_community(Path(__file__).resolve().parents[1] / "community.example.yaml")
