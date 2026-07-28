import logging
import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, EmailStr, Field

from ..config import Settings, get_settings
from ..errors import ProblemException
from ..security import Principal, current_operator, issue_token, verify_password

log = logging.getLogger(__name__)
router = APIRouter(prefix="/console", tags=["Console"])

# Devices missing this many consecutive heartbeats read as offline in the UI.
STALE_HEARTBEAT_MULTIPLIER = 3


class LoginRequest(BaseModel):
    tenant_slug: str = Field(min_length=2, max_length=64)
    email: EmailStr
    password: str = Field(min_length=8, max_length=256)


class LoginResponse(BaseModel):
    access_token: str
    expires_in: int
    tenant_id: uuid.UUID
    user_id: uuid.UUID
    role: str


class FleetDevice(BaseModel):
    device_id: uuid.UUID
    label: str | None
    model: str | None
    manufacturer: str | None
    os_version: str | None
    status: str
    seat_state: str | None
    battery_pct: int | None
    last_heartbeat_at: datetime | None
    online: bool
    network_profile: str | None
    current_task_id: uuid.UUID | None
    current_scenario: str | None


class RunSummary(BaseModel):
    run_id: uuid.UUID
    task_id: uuid.UUID
    task_name: str
    scenario_key: str | None
    target_package: str
    device_id: uuid.UUID
    device_label: str | None
    attempt: int
    outcome: str | None
    task_state: str
    assertions_passed: int
    assertions_failed: int
    started_at: datetime
    finished_at: datetime | None


class LogLine(BaseModel):
    id: int
    observed_at: datetime
    level: str
    message: str
    payload: dict[str, Any]
    device_id: uuid.UUID | None


class FleetStats(BaseModel):
    devices_total: int
    devices_online: int
    seats_used: int
    seat_limit: int
    tasks_queued: int
    tasks_running: int
    runs_failed_1h: int


@router.post("/login", response_model=LoginResponse)
async def login(
    request: Request,
    body: LoginRequest,
    settings: Settings = Depends(get_settings),
) -> LoginResponse:
    db = request.app.state.db
    row = await db.fetchrow(
        """
        SELECT u.id, u.tenant_id, u.password_hash, u.role::text AS role, u.is_active,
               t.token_epoch, t.status::text AS tenant_status
          FROM users u JOIN tenants t ON t.id = u.tenant_id
         WHERE t.slug = $1 AND u.email = $2
        """,
        body.tenant_slug,
        body.email,
    )

    # Same response for unknown user and wrong password so the endpoint does
    # not disclose which tenants have which accounts.
    if row is None or not verify_password(row["password_hash"], body.password):
        raise ProblemException(401, "Invalid credentials", "Email or password is incorrect.")
    if not row["is_active"]:
        raise ProblemException(403, "Account disabled", "This account is not active.")
    if row["tenant_status"] == "suspended":
        raise ProblemException(403, "Tenant suspended", "Tenant access is suspended.")

    token, ttl = issue_token(
        kind="operator",
        subject_id=row["id"],
        tenant_id=row["tenant_id"],
        token_version=1,
        tenant_epoch=row["token_epoch"],
        settings=settings,
    )
    await db.execute("UPDATE users SET last_login_at = now() WHERE id = $1", row["id"])

    return LoginResponse(
        access_token=token,
        expires_in=ttl,
        tenant_id=row["tenant_id"],
        user_id=row["id"],
        role=row["role"],
    )


@router.get("/fleet", response_model=list[FleetDevice])
async def fleet(
    request: Request,
    principal: Principal = Depends(current_operator),
    settings: Settings = Depends(get_settings),
) -> list[FleetDevice]:
    db = request.app.state.db
    stale_after = settings.default_poll_interval_seconds * STALE_HEARTBEAT_MULTIPLIER

    rows = await db.fetch(
        """
        SELECT d.id, d.label, d.model, d.manufacturer, d.os_version,
               d.status::text AS status, d.battery_pct, d.last_heartbeat_at,
               (d.last_heartbeat_at IS NOT NULL
                AND d.last_heartbeat_at > now() - make_interval(secs => $2)) AS online,
               np.name AS network_profile,
               s.state::text AS seat_state,
               t.id AS current_task_id,
               sc.key AS current_scenario
          FROM devices d
          LEFT JOIN network_profiles np ON np.id = d.network_profile_id
          LEFT JOIN licensing_seats s
                 ON s.device_id = d.id AND s.state IN ('reserved','active')
          LEFT JOIN automation_tasks t
                 ON t.leased_by_device_id = d.id AND t.state = 'leased'
          LEFT JOIN scenarios sc ON sc.id = t.scenario_id
         WHERE d.tenant_id = $1 AND d.status <> 'retired'
         ORDER BY online DESC, d.label NULLS LAST, d.enrolled_at
        """,
        principal.tenant_id,
        float(stale_after),
    )

    return [
        FleetDevice(
            device_id=r["id"], label=r["label"], model=r["model"],
            manufacturer=r["manufacturer"], os_version=r["os_version"],
            status=r["status"], seat_state=r["seat_state"],
            battery_pct=r["battery_pct"], last_heartbeat_at=r["last_heartbeat_at"],
            online=bool(r["online"]), network_profile=r["network_profile"],
            current_task_id=r["current_task_id"], current_scenario=r["current_scenario"],
        )
        for r in rows
    ]


@router.get("/runs", response_model=list[RunSummary])
async def runs(
    request: Request,
    principal: Principal = Depends(current_operator),
    limit: int = Query(default=50, ge=1, le=200),
    device_id: uuid.UUID | None = None,
    outcome: Literal["succeeded", "failed", "timed_out", "abandoned"] | None = None,
) -> list[RunSummary]:
    db = request.app.state.db
    rows = await db.fetch(
        """
        SELECT r.id AS run_id, r.task_id, r.attempt, r.outcome::text AS outcome,
               r.assertions_passed, r.assertions_failed, r.started_at, r.finished_at,
               r.device_id, d.label AS device_label,
               t.name AS task_name, t.state::text AS task_state, t.target_package,
               sc.key AS scenario_key
          FROM task_runs r
          JOIN automation_tasks t ON t.id = r.task_id
          LEFT JOIN devices d   ON d.id = r.device_id
          LEFT JOIN scenarios sc ON sc.id = t.scenario_id
         WHERE r.tenant_id = $1
           AND ($2::uuid IS NULL OR r.device_id = $2)
           AND ($3::text IS NULL OR r.outcome::text = $3)
         ORDER BY r.started_at DESC
         LIMIT $4
        """,
        principal.tenant_id, device_id, outcome, limit,
    )
    return [RunSummary(**dict(r)) for r in rows]


@router.get("/runs/{run_id}/logs", response_model=list[LogLine])
async def run_logs(
    request: Request,
    run_id: uuid.UUID,
    principal: Principal = Depends(current_operator),
    after_id: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=1000),
) -> list[LogLine]:
    db = request.app.state.db
    rows = await db.fetch(
        """
        SELECT id, observed_at, level::text AS level, message, payload, device_id
          FROM execution_logs
         WHERE tenant_id = $1 AND run_id = $2 AND id > $3
         ORDER BY observed_at, id
         LIMIT $4
        """,
        principal.tenant_id, run_id, after_id, limit,
    )
    return [LogLine(**dict(r)) for r in rows]


@router.get("/logs", response_model=list[LogLine])
async def tail_logs(
    request: Request,
    principal: Principal = Depends(current_operator),
    after_id: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=1000),
    min_level: Literal["trace", "debug", "info", "warn", "error", "fatal"] = "info",
) -> list[LogLine]:
    """Cursor-paged tail. Clients poll with the highest id they have seen.

    Cursor paging rather than offset so a high-volume stream cannot skip or
    repeat lines as new rows land between requests.
    """
    order = ["trace", "debug", "info", "warn", "error", "fatal"]
    allowed = order[order.index(min_level):]

    db = request.app.state.db
    rows = await db.fetch(
        """
        SELECT id, observed_at, level::text AS level, message, payload, device_id
          FROM execution_logs
         WHERE tenant_id = $1 AND id > $2 AND level::text = ANY($3::text[])
         ORDER BY id
         LIMIT $4
        """,
        principal.tenant_id, after_id, allowed, limit,
    )
    return [LogLine(**dict(r)) for r in rows]


@router.get("/stats", response_model=FleetStats)
async def stats(
    request: Request,
    principal: Principal = Depends(current_operator),
    settings: Settings = Depends(get_settings),
) -> FleetStats:
    db = request.app.state.db
    stale_after = settings.default_poll_interval_seconds * STALE_HEARTBEAT_MULTIPLIER

    row = await db.fetchrow(
        """
        SELECT
          (SELECT count(*) FROM devices
            WHERE tenant_id = $1 AND status <> 'retired')                AS devices_total,
          (SELECT count(*) FROM devices
            WHERE tenant_id = $1 AND status = 'active'
              AND last_heartbeat_at > now() - make_interval(secs => $2)) AS devices_online,
          (SELECT count(*) FROM licensing_seats
            WHERE tenant_id = $1 AND state IN ('reserved','active'))     AS seats_used,
          (SELECT seat_limit FROM tenants WHERE id = $1)                 AS seat_limit,
          (SELECT count(*) FROM automation_tasks
            WHERE tenant_id = $1 AND state = 'queued')                   AS tasks_queued,
          (SELECT count(*) FROM automation_tasks
            WHERE tenant_id = $1 AND state IN ('leased','running'))      AS tasks_running,
          (SELECT count(*) FROM task_runs
            WHERE tenant_id = $1 AND outcome IN ('failed','timed_out')
              AND started_at > now() - interval '1 hour')                AS runs_failed_1h
        """,
        principal.tenant_id,
        float(stale_after),
    )
    return FleetStats(**dict(row))
