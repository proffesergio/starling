import logging
from datetime import UTC, datetime

import asyncpg
from fastapi import APIRouter, Depends, Request

from ..config import Settings, get_settings
from ..errors import ProblemException
from ..schemas import (
    DeviceRegistrationRequest,
    DeviceRegistrationResponse,
    HeartbeatRequest,
    HeartbeatResponse,
)
from ..security import (
    Principal,
    current_device,
    hash_enrollment_code,
    hash_fingerprint,
    issue_token,
)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/devices", tags=["Enrollment"])


@router.post("/register", response_model=DeviceRegistrationResponse, status_code=201)
async def register_device(
    request: Request,
    body: DeviceRegistrationRequest,
    settings: Settings = Depends(get_settings),
) -> DeviceRegistrationResponse:
    db = request.app.state.db
    code_hash = hash_enrollment_code(body.enrollment_code)
    fp_hash = hash_fingerprint(body.fingerprint, settings)

    async with db.transaction() as conn:
        token_row = await conn.fetchrow(
            """
            SELECT e.id, e.tenant_id, e.use_count, e.max_uses, t.token_epoch
              FROM enrollment_tokens e JOIN tenants t ON t.id = e.tenant_id
             WHERE e.code_hash = $1
               AND e.revoked_at IS NULL
               AND e.expires_at > now()
               AND t.status <> 'suspended'
             FOR UPDATE OF e
            """,
            code_hash,
        )
        if token_row is None:
            raise ProblemException(
                401, "Invalid enrollment code", "Code is unknown, expired, or revoked."
            )
        if token_row["use_count"] >= token_row["max_uses"]:
            raise ProblemException(
                401, "Enrollment code exhausted", "This code has no uses remaining."
            )

        tenant_id = token_row["tenant_id"]

        # Re-enrollment of a known device rotates its credential without
        # consuming another seat; token_version bump invalidates the old JWT.
        existing = await conn.fetchrow(
            "SELECT id, token_version FROM devices "
            "WHERE tenant_id = $1 AND fingerprint_hash = $2 FOR UPDATE",
            tenant_id,
            fp_hash,
        )

        if existing is not None:
            device_row = await conn.fetchrow(
                """
                UPDATE devices
                   SET token_version = token_version + 1,
                       status = CASE WHEN status = 'retired' THEN 'pending'::device_status
                                     ELSE status END,
                       label = COALESCE($3, label),
                       manufacturer = COALESCE($4, manufacturer),
                       model = COALESCE($5, model),
                       os_version = COALESCE($6, os_version),
                       sdk_int = COALESCE($7, sdk_int),
                       client_version = COALESCE($8, client_version)
                 WHERE id = $1 AND tenant_id = $2
                 RETURNING id, token_version
                """,
                existing["id"], tenant_id, body.label, body.manufacturer,
                body.model, body.os_version, body.sdk_int, body.client_version,
            )
        else:
            device_row = await conn.fetchrow(
                """
                INSERT INTO devices (tenant_id, fingerprint_hash, label, manufacturer,
                                     model, os_version, sdk_int, client_version, status)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 'active')
                RETURNING id, token_version
                """,
                tenant_id, fp_hash, body.label, body.manufacturer,
                body.model, body.os_version, body.sdk_int, body.client_version,
            )

        device_id = device_row["id"]

        seat = await conn.fetchrow(
            "SELECT id FROM licensing_seats "
            "WHERE device_id = $1 AND state IN ('reserved','active')",
            device_id,
        )
        if seat is None:
            try:
                seat = await conn.fetchrow(
                    """
                    INSERT INTO licensing_seats (tenant_id, device_id, state, assigned_at)
                    VALUES ($1, $2, 'active', now())
                    RETURNING id
                    """,
                    tenant_id,
                    device_id,
                )
            except asyncpg.exceptions.CheckViolationError as exc:
                # Raised by the enforce_seat_limit trigger.
                raise ProblemException(
                    409, "Seat limit reached", "No licensing seats remain for this tenant."
                ) from exc

        await conn.execute(
            "UPDATE enrollment_tokens SET use_count = use_count + 1 WHERE id = $1",
            token_row["id"],
        )

        access_token, ttl = issue_token(
            kind="device",
            subject_id=device_id,
            tenant_id=tenant_id,
            token_version=device_row["token_version"],
            tenant_epoch=token_row["token_epoch"],
            settings=settings,
        )

    log.info("device %s enrolled for tenant %s", device_id, tenant_id)
    return DeviceRegistrationResponse(
        device_id=device_id,
        tenant_id=tenant_id,
        access_token=access_token,
        expires_in=ttl,
        seat_id=seat["id"],
        poll_interval_seconds=settings.default_poll_interval_seconds,
    )


@router.post("/heartbeat", response_model=HeartbeatResponse)
async def heartbeat(
    request: Request,
    body: HeartbeatRequest,
    principal: Principal = Depends(current_device),
    settings: Settings = Depends(get_settings),
) -> HeartbeatResponse:
    db = request.app.state.db
    client_host = request.client.host if request.client else None

    row = await db.fetchrow(
        """
        WITH updated AS (
            UPDATE devices
               SET last_heartbeat_at = now(),
                   battery_pct    = COALESCE($3, battery_pct),
                   client_version = COALESCE($4, client_version),
                   last_seen_ip   = COALESCE($5::inet, last_seen_ip)
             WHERE id = $1 AND tenant_id = $2
             RETURNING id, status
        )
        SELECT u.status,
               (SELECT state::text FROM licensing_seats
                 WHERE device_id = u.id AND state IN ('reserved','active')
                 LIMIT 1) AS seat_state
          FROM updated u
        """,
        principal.subject_id, principal.tenant_id,
        body.battery_pct, body.client_version, client_host,
    )
    if row is None:
        raise ProblemException(401, "Unknown device", "Device no longer exists.")

    directives: list[str] = []
    if row["seat_state"] is None:
        directives.append("halt")
    elif row["status"] == "suspended":
        directives.append("drain")

    return HeartbeatResponse(
        server_time=datetime.now(UTC),
        poll_interval_seconds=settings.default_poll_interval_seconds,
        seat_state=row["seat_state"],
        directives=directives or ["none"],
    )
