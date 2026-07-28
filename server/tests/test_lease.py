"""Database-backed tests of the task lease path.

Verifies that concurrent pollers never receive the same task, and that an
expired lease is requeued until attempts are exhausted.
"""

import asyncio
import uuid

import asyncpg
import pytest

from app.db import LEASE_NEXT_TASK, REQUEUE_EXPIRED_LEASES

from .conftest import TEST_DSN, requires_db

pytestmark = [pytest.mark.asyncio, requires_db]


async def _make_queued_task(db, tenant) -> uuid.UUID:
    await db.execute(
        "INSERT INTO authorized_packages (tenant_id, package_name, basis, evidence_ref) "
        "VALUES ($1, 'com.acme.app', 'first_party', 'ticket') "
        "ON CONFLICT DO NOTHING",
        tenant,
    )
    bundle = await db.fetchval(
        "INSERT INTO test_bundles "
        "(tenant_id, target_package, test_package, version_name, artifact_sha256, artifact_uri) "
        "VALUES ($1, 'com.acme.app', 'com.acme.app.test', '1.0', $2, 'file://x') RETURNING id",
        tenant, bytes(32),
    )
    scenario = await db.fetchval(
        "INSERT INTO scenarios (tenant_id, bundle_id, key, display_name, junit_target) "
        "VALUES ($1, $2, $3, 'S', 'com.acme.app.test.T#a') RETURNING id",
        tenant, bundle, f"s.{uuid.uuid4().hex[:8]}",
    )
    return await db.fetchval(
        "INSERT INTO automation_tasks "
        "(tenant_id, scenario_id, target_package, name, state) "
        "VALUES ($1, $2, 'com.acme.app', 'T', 'queued') RETURNING id",
        tenant, scenario,
    )


async def _device(db, tenant, tag: bytes) -> uuid.UUID:
    return await db.fetchval(
        "INSERT INTO devices (tenant_id, fingerprint_hash, status) "
        "VALUES ($1, $2, 'active') RETURNING id",
        tenant, tag,
    )


async def test_single_task_leased_once_under_concurrency(db, tenant) -> None:
    await _make_queued_task(db, tenant)
    d1 = await _device(db, tenant, b"dev1")
    d2 = await _device(db, tenant, b"dev2")

    # Two independent connections race for the one queued task.
    c1 = await asyncpg.connect(TEST_DSN)
    c2 = await asyncpg.connect(TEST_DSN)
    try:
        async def lease(conn, device):
            async with conn.transaction():
                return await conn.fetchrow(LEASE_NEXT_TASK, device, tenant)

        r1, r2 = await asyncio.gather(lease(c1, d1), lease(c2, d2))
    finally:
        await c1.close()
        await c2.close()

    winners = [r for r in (r1, r2) if r is not None]
    assert len(winners) == 1, "exactly one poller should win the lease"


async def test_expired_lease_is_requeued(db, tenant) -> None:
    task_id = await _make_queued_task(db, tenant)
    device = await _device(db, tenant, b"dev-exp")

    async with db.transaction():
        await db.fetchrow(LEASE_NEXT_TASK, device, tenant)

    assert await db.fetchval(
        "SELECT state::text FROM automation_tasks WHERE id = $1", task_id
    ) == "leased"

    # Force the lease into the past, then run the reaper.
    await db.execute(
        "UPDATE automation_tasks SET lease_expires_at = now() - interval '1 minute' "
        "WHERE id = $1",
        task_id,
    )
    requeued = await db.fetch(REQUEUE_EXPIRED_LEASES)
    assert task_id in [r["id"] for r in requeued]
    assert await db.fetchval(
        "SELECT state::text FROM automation_tasks WHERE id = $1", task_id
    ) == "queued"
