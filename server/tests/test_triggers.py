"""Database-backed tests of the enforcement triggers.

These assert the invariants the application relies on being true even when the
API layer is bypassed. They run only when TEST_DATABASE_URL is set.
"""

import os
import uuid

import asyncpg
import pytest

from .conftest import requires_db

pytestmark = [pytest.mark.asyncio, requires_db]


async def test_unauthorized_package_cannot_be_queued(db, tenant) -> None:
    with pytest.raises(asyncpg.exceptions.CheckViolationError):
        await db.execute(
            "INSERT INTO automation_tasks (tenant_id, name, target_package, state) "
            "VALUES ($1, 'x', 'com.example.unauth', 'queued')",
            tenant,
        )


async def test_draft_with_unauthorized_package_is_allowed(db, tenant) -> None:
    tid = await db.fetchval(
        "INSERT INTO automation_tasks (tenant_id, name, target_package, state) "
        "VALUES ($1, 'draft', 'com.example.unauth', 'draft') RETURNING id",
        tenant,
    )
    assert tid is not None


async def test_seat_limit_is_enforced(db, tenant) -> None:
    # tenant fixture has seat_limit 3.
    for i in range(3):
        d = await db.fetchval(
            "INSERT INTO devices (tenant_id, fingerprint_hash, status) "
            "VALUES ($1, $2, 'active') RETURNING id",
            tenant, bytes([i]) * 4,
        )
        await db.execute(
            "INSERT INTO licensing_seats (tenant_id, device_id, state, assigned_at) "
            "VALUES ($1, $2, 'active', now())",
            tenant, d,
        )
    over = await db.fetchval(
        "INSERT INTO devices (tenant_id, fingerprint_hash, status) "
        "VALUES ($1, $2, 'active') RETURNING id",
        tenant, b"over",
    )
    with pytest.raises(asyncpg.exceptions.CheckViolationError):
        await db.execute(
            "INSERT INTO licensing_seats (tenant_id, device_id, state, assigned_at) "
            "VALUES ($1, $2, 'active', now())",
            tenant, over,
        )


async def test_dispatchable_task_requires_scenario(db, tenant) -> None:
    await db.execute(
        "INSERT INTO authorized_packages (tenant_id, package_name, basis, evidence_ref) "
        "VALUES ($1, 'com.acme.app', 'first_party', 'ticket-1')",
        tenant,
    )
    with pytest.raises(asyncpg.exceptions.CheckViolationError):
        await db.execute(
            "INSERT INTO automation_tasks (tenant_id, name, target_package, state) "
            "VALUES ($1, 'x', 'com.acme.app', 'queued')",
            tenant,
        )


async def test_token_status_derivation(db, tenant) -> None:
    profile = await db.fetchval(
        "INSERT INTO social_profiles (tenant_id, profile_name, platform, external_id) "
        "VALUES ($1, 'P', 'META_PAGE', $2) RETURNING id",
        tenant, f"pg_{uuid.uuid4().hex[:8]}",
    )
    # Freshly created profile with no credential defaults to needs_reauth.
    assert await db.fetchval(
        "SELECT status::text FROM social_profiles WHERE id = $1", profile
    ) == "needs_reauth"

    await db.execute(
        "INSERT INTO api_credentials "
        "(profile_id, tenant_id, access_token_ct, access_token_nonce, wrapped_dek, "
        " dek_nonce, kek_id, token_expires_at) "
        "VALUES ($1, $2, $3, $4, $5, $6, 'v1', now() + interval '45 days')",
        profile, tenant, b"ct", bytes(12), b"dek", bytes(12),
    )
    assert await db.fetchval(
        "SELECT status::text FROM social_profiles WHERE id = $1", profile
    ) == "active"

    await db.execute(
        "UPDATE api_credentials SET refresh_failure_count = 3 WHERE profile_id = $1",
        profile,
    )
    assert await db.fetchval(
        "SELECT status::text FROM social_profiles WHERE id = $1", profile
    ) == "needs_reauth"


async def test_media_from_other_tenant_rejected(db, tenant) -> None:
    other = await db.fetchval(
        "INSERT INTO tenants (slug, display_name, seat_limit, status) "
        "VALUES ($1, 'Other', 5, 'active') RETURNING id",
        f"o-{uuid.uuid4().hex[:8]}",
    )
    try:
        profile = await db.fetchval(
            "INSERT INTO social_profiles (tenant_id, profile_name, platform, external_id) "
            "VALUES ($1, 'P', 'META_PAGE', $2) RETURNING id",
            tenant, f"pg_{uuid.uuid4().hex[:8]}",
        )
        await db.execute(
            "INSERT INTO api_credentials "
            "(profile_id, tenant_id, access_token_ct, access_token_nonce, wrapped_dek, "
            " dek_nonce, kek_id, token_expires_at) "
            "VALUES ($1, $2, $3, $4, $5, $6, 'v1', now() + interval '45 days')",
            profile, tenant, b"ct", bytes(12), b"dek", bytes(12),
        )
        foreign_asset = await db.fetchval(
            "INSERT INTO media_assets "
            "(tenant_id, object_key, mime_type, state, actual_bytes, uploaded_at, "
            " upload_expires_at) "
            "VALUES ($1, $2, 'image/png', 'uploaded', 10, now(), now() + interval '1 hour') "
            "RETURNING id",
            other, f"t/{other}/x.png",
        )
        with pytest.raises(asyncpg.exceptions.CheckViolationError):
            await db.execute(
                "INSERT INTO content_queue "
                "(tenant_id, profile_id, post_body_text, scheduled_publish_time, media_asset_id) "
                "VALUES ($1, $2, 'x', now() + interval '1 hour', $3)",
                tenant, profile, foreign_asset,
            )
    finally:
        await db.execute("DELETE FROM tenants WHERE id = $1", other)
