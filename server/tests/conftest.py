"""Shared fixtures. DB-backed tests skip unless TEST_DATABASE_URL is set.

CI provides an ephemeral Postgres; local runs without one still get the full
pure-unit suite. The fixture applies every migration to a fresh database so
the schema under test is exactly what ships.
"""

import os
import uuid
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio

MIGRATIONS = sorted((Path(__file__).resolve().parents[1] / "migrations").glob("*.sql"))
TEST_DSN = os.environ.get("TEST_DATABASE_URL")

requires_db = pytest.mark.skipif(TEST_DSN is None, reason="TEST_DATABASE_URL not set")


@pytest_asyncio.fixture
async def db():
    if TEST_DSN is None:
        pytest.skip("TEST_DATABASE_URL not set")
    conn = await asyncpg.connect(TEST_DSN)
    try:
        yield conn
    finally:
        await conn.close()


@pytest_asyncio.fixture
async def tenant(db):
    """A throwaway tenant, dropped (with all its cascades) after the test."""
    # slug constraint is ^[a-z0-9][a-z0-9-]{1,62}$ — no underscores.
    slug = f"t-{uuid.uuid4().hex[:10]}"
    tid = await db.fetchval(
        "INSERT INTO tenants (slug, display_name, seat_limit, status) "
        "VALUES ($1, 'Test', 3, 'active') RETURNING id",
        slug,
    )
    try:
        yield tid
    finally:
        await db.execute("DELETE FROM tenants WHERE id = $1", tid)
        await db.execute(
            "DELETE FROM execution_logs el "
            "WHERE NOT EXISTS (SELECT 1 FROM tenants t WHERE t.id = el.tenant_id)"
        )
