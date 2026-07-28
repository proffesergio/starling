"""Platform-admin routes — cross-tenant operations, no tenant content.

Every reachable query here is aggregate or operational: counts, seat limits,
tenant status, webhook health. None select post bodies, tokens, or interaction
text. That is a property of what the routes ask for, backed by the fact that
the admin principal carries no tenant scope to bind a content query to.

Every mutating action writes platform_audit_log before returning.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, EmailStr, Field

from ..config import Settings, get_settings
from ..errors import ProblemException
from ..security import current_platform_admin, issue_admin_token, verify_password

log = logging.getLogger(__name__)
router = APIRouter(prefix="/admin", tags=["Platform Admin"])


class AdminLoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=256)


class AdminLoginResponse(BaseModel):
    access_token: str
    expires_in: int
    admin_id: uuid.UUID


class TenantRow(BaseModel):
    tenant_id: uuid.UUID
    slug: str
    display_name: str
    status: str
    seat_limit: int
    seats_used: int
    devices: int
    profiles: int
    posts_queued: int
    created_at: datetime


class SeatLimitRequest(BaseModel):
    seat_limit: int = Field(ge=0, le=10000)


class TenantStatusRequest(BaseModel):
    status: str = Field(pattern="^(active|suspended)$")


class WebhookHealthRow(BaseModel):
    outcome: str
    count: int


async def _audit(
    request: Request,
    admin_id: uuid.UUID,
    action: str,
    *,
    target_tenant: uuid.UUID | None = None,
    detail: dict | None = None,
) -> None:
    source_ip = request.client.host if request.client else None
    await request.app.state.db.execute(
        """
        INSERT INTO platform_audit_log (admin_id, action, target_tenant, detail, source_ip)
        VALUES ($1, $2, $3, $4, $5)
        """,
        admin_id, action, target_tenant, detail or {}, source_ip,
    )


@router.post("/login", response_model=AdminLoginResponse)
async def admin_login(
    request: Request,
    body: AdminLoginRequest,
    settings: Settings = Depends(get_settings),
) -> AdminLoginResponse:
    row = await request.app.state.db.fetchrow(
        "SELECT id, password_hash, is_active FROM platform_admins WHERE email = $1",
        body.email,
    )
    if row is None or not verify_password(row["password_hash"], body.password):
        raise ProblemException(401, "Invalid credentials", "Email or password is incorrect.")
    if not row["is_active"]:
        raise ProblemException(403, "Account disabled", "This admin account is not active.")

    token, ttl = issue_admin_token(row["id"], settings)
    await request.app.state.db.execute(
        "UPDATE platform_admins SET last_login_at = now() WHERE id = $1", row["id"]
    )
    await _audit(request, row["id"], "admin.login")
    return AdminLoginResponse(access_token=token, expires_in=ttl, admin_id=row["id"])


@router.get("/tenants", response_model=list[TenantRow])
async def list_tenants(
    request: Request,
    admin_id: uuid.UUID = Depends(current_platform_admin),
) -> list[TenantRow]:
    rows = await request.app.state.db.fetch(
        """
        SELECT t.id, t.slug, t.display_name, t.status::text AS status,
               t.seat_limit, t.created_at,
               (SELECT count(*) FROM licensing_seats s
                 WHERE s.tenant_id = t.id AND s.state IN ('reserved','active')) AS seats_used,
               (SELECT count(*) FROM devices d
                 WHERE d.tenant_id = t.id AND d.status <> 'retired') AS devices,
               (SELECT count(*) FROM social_profiles p WHERE p.tenant_id = t.id) AS profiles,
               (SELECT count(*) FROM content_queue q
                 WHERE q.tenant_id = t.id AND q.delivery_status = 'pending') AS posts_queued
          FROM tenants t
         ORDER BY t.created_at DESC
        """,
    )
    return [
        TenantRow(
            tenant_id=r["id"], slug=r["slug"], display_name=r["display_name"],
            status=r["status"], seat_limit=r["seat_limit"], seats_used=r["seats_used"],
            devices=r["devices"], profiles=r["profiles"], posts_queued=r["posts_queued"],
            created_at=r["created_at"],
        )
        for r in rows
    ]


@router.patch("/tenants/{tenant_id}/seat-limit", response_model=TenantRow)
async def set_seat_limit(
    request: Request,
    tenant_id: uuid.UUID,
    body: SeatLimitRequest,
    admin_id: uuid.UUID = Depends(current_platform_admin),
) -> TenantRow:
    db = request.app.state.db
    # Refuse to set a limit below seats already in use — silently orphaning
    # live devices would be worse than rejecting the change.
    in_use = await db.fetchval(
        "SELECT count(*) FROM licensing_seats "
        "WHERE tenant_id = $1 AND state IN ('reserved','active')",
        tenant_id,
    )
    if in_use is None:
        raise ProblemException(404, "Unknown tenant", "No such tenant.")
    if body.seat_limit < in_use:
        raise ProblemException(
            409, "Below current usage",
            f"{in_use} seats are in use; cannot set the limit below that.",
        )

    old = await db.fetchval("SELECT seat_limit FROM tenants WHERE id = $1", tenant_id)
    await db.execute(
        "UPDATE tenants SET seat_limit = $2 WHERE id = $1", tenant_id, body.seat_limit
    )
    await _audit(
        request, admin_id, "tenant.seat_limit",
        target_tenant=tenant_id, detail={"from": old, "to": body.seat_limit},
    )
    return await _one_tenant(db, tenant_id)


@router.patch("/tenants/{tenant_id}/status", response_model=TenantRow)
async def set_tenant_status(
    request: Request,
    tenant_id: uuid.UUID,
    body: TenantStatusRequest,
    admin_id: uuid.UUID = Depends(current_platform_admin),
) -> TenantRow:
    db = request.app.state.db
    exists = await db.fetchval("SELECT 1 FROM tenants WHERE id = $1", tenant_id)
    if exists is None:
        raise ProblemException(404, "Unknown tenant", "No such tenant.")

    # Bumping token_epoch on suspend invalidates every outstanding device and
    # operator token for the tenant immediately, not at expiry.
    if body.status == "suspended":
        await db.execute(
            "UPDATE tenants SET status = 'suspended', token_epoch = token_epoch + 1 "
            "WHERE id = $1",
            tenant_id,
        )
    else:
        await db.execute(
            "UPDATE tenants SET status = 'active' WHERE id = $1 AND status <> 'active'",
            tenant_id,
        )
    await _audit(
        request, admin_id, f"tenant.{body.status}", target_tenant=tenant_id,
    )
    return await _one_tenant(db, tenant_id)


@router.get("/webhook-health", response_model=list[WebhookHealthRow])
async def webhook_health(
    request: Request,
    admin_id: uuid.UUID = Depends(current_platform_admin),
    hours: int = 24,
) -> list[WebhookHealthRow]:
    rows = await request.app.state.db.fetch(
        """
        SELECT outcome::text AS outcome, count(*) AS count
          FROM webhook_deliveries
         WHERE received_at > now() - make_interval(hours => $1)
         GROUP BY outcome
         ORDER BY count DESC
        """,
        hours,
    )
    return [WebhookHealthRow(outcome=r["outcome"], count=r["count"]) for r in rows]


async def _one_tenant(db, tenant_id: uuid.UUID) -> TenantRow:
    r = await db.fetchrow(
        """
        SELECT t.id, t.slug, t.display_name, t.status::text AS status,
               t.seat_limit, t.created_at,
               (SELECT count(*) FROM licensing_seats s
                 WHERE s.tenant_id = t.id AND s.state IN ('reserved','active')) AS seats_used,
               (SELECT count(*) FROM devices d
                 WHERE d.tenant_id = t.id AND d.status <> 'retired') AS devices,
               (SELECT count(*) FROM social_profiles p WHERE p.tenant_id = t.id) AS profiles,
               (SELECT count(*) FROM content_queue q
                 WHERE q.tenant_id = t.id AND q.delivery_status = 'pending') AS posts_queued
          FROM tenants t WHERE t.id = $1
        """,
        tenant_id,
    )
    return TenantRow(
        tenant_id=r["id"], slug=r["slug"], display_name=r["display_name"],
        status=r["status"], seat_limit=r["seat_limit"], seats_used=r["seats_used"],
        devices=r["devices"], profiles=r["profiles"], posts_queued=r["posts_queued"],
        created_at=r["created_at"],
    )
