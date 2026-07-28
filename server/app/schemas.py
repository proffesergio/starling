import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class DeviceRegistrationRequest(BaseModel):
    enrollment_code: str = Field(min_length=8, max_length=64)
    fingerprint: str = Field(min_length=16, max_length=256)
    label: str | None = Field(default=None, max_length=120)
    manufacturer: str | None = Field(default=None, max_length=64)
    model: str | None = Field(default=None, max_length=64)
    os_version: str | None = Field(default=None, max_length=32)
    sdk_int: int | None = Field(default=None, ge=21, le=100)
    client_version: str | None = Field(default=None, max_length=32)


class DeviceRegistrationResponse(BaseModel):
    device_id: uuid.UUID
    tenant_id: uuid.UUID
    access_token: str
    expires_in: int
    seat_id: uuid.UUID
    poll_interval_seconds: int


class HeartbeatRequest(BaseModel):
    battery_pct: int | None = Field(default=None, ge=0, le=100)
    client_version: str | None = Field(default=None, max_length=32)
    active_task_id: uuid.UUID | None = None


class HeartbeatResponse(BaseModel):
    server_time: datetime
    poll_interval_seconds: int
    seat_state: str | None
    directives: list[Literal["none", "drain", "reenroll", "halt"]] = ["none"]


class NetworkProfile(BaseModel):
    name: str
    purpose: str
    proxy_host: str | None
    proxy_port: int | None
    egress_country: str | None


class TaskLease(BaseModel):
    task_id: uuid.UUID
    run_id: uuid.UUID
    attempt: int
    name: str
    target_package: str
    scenario_key: str
    junit_target: str
    test_package: str
    runner_class: str
    artifact_uri: str
    artifact_sha256: str
    parameters: dict[str, Any] = {}
    network_profile: NetworkProfile | None = None
    lease_expires_at: datetime
    timeout_seconds: int


class TaskResultRequest(BaseModel):
    run_id: uuid.UUID
    outcome: Literal["succeeded", "failed", "timed_out", "abandoned"]
    assertions_passed: int = Field(default=0, ge=0)
    assertions_failed: int = Field(default=0, ge=0)
    summary: dict[str, Any] = {}


class LogEntry(BaseModel):
    observed_at: datetime
    message: str = Field(max_length=8192)
    client_seq: int | None = None
    level: Literal["trace", "debug", "info", "warn", "error", "fatal"] = "info"
    task_id: uuid.UUID | None = None
    run_id: uuid.UUID | None = None
    payload: dict[str, Any] = {}


class LogBatchRequest(BaseModel):
    entries: list[LogEntry] = Field(min_length=1, max_length=500)


class LogBatchResponse(BaseModel):
    accepted: int
    duplicates: int
