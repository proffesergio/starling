# Starling — Device Fleet Orchestration

Control plane for enterprise-owned Android device fleets running instrumented
UI test workloads.

## Scope constraint

Tasks may only target packages registered in `authorized_packages` with a
recorded `basis` (`first_party`, `contracted`, `internal_build`) and an
`evidence_ref`. A database trigger blocks any task leaving `draft` whose
`target_package` is not authorised for its tenant, so an unauthorised target
cannot be dispatched even if the API layer is bypassed.

## Network data flow

```
┌────────────────────┐         ┌──────────────────┐         ┌──────────────┐
│  Android Client    │         │   API Gateway    │         │  Web Console │
│  (Kotlin, fleet)   │         │   (TLS, WAF,     │         │  (React/TS)  │
│                    │         │    rate limit)   │         │              │
└─────────┬──────────┘         └────────┬─────────┘         └──────┬───────┘
          │                             │                          │
          │  1. POST /devices/register  │                          │
          │     {enrollment_code,       │                          │
          │      fingerprint}           │                          │
          ├────────────────────────────►│                          │
          │  ◄─── device JWT + seat ────┤                          │
          │                             │                          │
          │  2. POST /devices/heartbeat │   (every N seconds)      │
          ├────────────────────────────►│                          │
          │  ◄─ poll_interval, directives                          │
          │                             │                          │
          │  3. POST /tasks/next        │                          │
          ├────────────────────────────►│                          │
          │  ◄── 200 TaskLease | 204 ───┤                          │
          │                             │                          │
          │  4. POST /telemetry/log     │   (batched, ≤500)        │
          ├────────────────────────────►│                          │
          │                             │                          │
          │  5. POST /tasks/{id}/result │                          │
          ├────────────────────────────►│                          │
          │                             │                          │
          │                             │  operator JWT            │
          │                             │◄─────────────────────────┤
          │                             │  create task, view logs  │
          │                             ├─────────────────────────►│
          │                             │  SSE/WS live telemetry   │
          ▼                             ▼                          ▼
                            ┌───────────────────────┐
                            │  Orchestration Core   │
                            │  (FastAPI, asyncpg)   │
                            │  ├ lease reaper (30s) │
                            │  └ seat accounting    │
                            └───────────┬───────────┘
                                        │
                            ┌───────────▼───────────┐
                            │   PostgreSQL 15+      │
                            │  tenants / devices    │
                            │  licensing_seats      │
                            │  automation_tasks     │
                            │  task_runs            │
                            │  execution_logs (part)│
                            └───────────────────────┘
```

### Trust boundaries

| Boundary | Credential | Reachable endpoints |
|---|---|---|
| Client → Gateway | Device JWT (`knd=device`) | `/devices/*`, `/tasks/next`, `/tasks/{id}/result`, `/telemetry/log` |
| Console → Gateway | Operator JWT (`knd=operator`) | Console/admin routes only |
| Core → Postgres | Pooled service role | — |

Device and operator tokens are not interchangeable: `current_device` rejects
operator tokens and `current_operator` rejects device tokens.

### Revocation

Every request re-checks `devices.token_version` and `tenants.token_epoch`
against the token claims. Bumping either invalidates outstanding tokens
immediately rather than at expiry — suspending a device or rotating a tenant
takes effect on the next request.

### Dispatch semantics

`/tasks/next` leases with `FOR UPDATE SKIP LOCKED`, so concurrent pollers never
receive the same task. Each lease opens a `task_runs` row (one per attempt).
A background reaper requeues leases past `lease_expires_at` until
`max_attempts` is exhausted, then marks the task `expired`.

Log ingest is at-least-once; the server deduplicates on
`(device_id, client_seq, observed_at)`, so replaying a batch after a network
failure is safe.

## Running locally

```bash
cd server
python -m venv .venv && ./.venv/Scripts/python -m pip install -r requirements.txt
cp .env.example .env          # then fill JWT_SECRET and FINGERPRINT_SALT

createdb starling
psql -d starling -f migrations/0001_init.sql
psql -d starling -f migrations/0002_authorized_packages.sql

./.venv/Scripts/python -m uvicorn app.main:app --reload --port 8080
```

`GET /healthz` is liveness; `GET /readyz` checks the pool. Interactive docs at
`/docs` outside production.
