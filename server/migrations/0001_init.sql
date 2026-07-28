-- Starling Device Fleet Orchestration — initial schema
-- Target: PostgreSQL 15+

BEGIN;

CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS citext;

-- ---------------------------------------------------------------------------
-- Enumerations
-- ---------------------------------------------------------------------------

CREATE TYPE tenant_status  AS ENUM ('trial', 'active', 'past_due', 'suspended');
CREATE TYPE user_role      AS ENUM ('owner', 'admin', 'operator', 'viewer');
CREATE TYPE device_status  AS ENUM ('pending', 'active', 'suspended', 'retired');
CREATE TYPE seat_state     AS ENUM ('reserved', 'active', 'released', 'revoked');
CREATE TYPE task_state     AS ENUM ('draft', 'queued', 'leased', 'running',
                                    'succeeded', 'failed', 'cancelled', 'expired');
CREATE TYPE run_outcome    AS ENUM ('succeeded', 'failed', 'timed_out', 'abandoned');
CREATE TYPE log_level      AS ENUM ('trace', 'debug', 'info', 'warn', 'error', 'fatal');

-- ---------------------------------------------------------------------------
-- Shared trigger: maintain updated_at
-- ---------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION set_updated_at() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at := now();
    RETURN NEW;
END;
$$;

-- ---------------------------------------------------------------------------
-- tenants
-- ---------------------------------------------------------------------------

CREATE TABLE tenants (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    slug            citext NOT NULL UNIQUE,
    display_name    text   NOT NULL,
    status          tenant_status NOT NULL DEFAULT 'trial',
    seat_limit      integer NOT NULL DEFAULT 5,
    -- Bumping this invalidates every device JWT issued to the tenant.
    token_epoch     integer NOT NULL DEFAULT 1,
    contact_email   citext,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),

    CONSTRAINT tenants_seat_limit_nonneg CHECK (seat_limit >= 0),
    CONSTRAINT tenants_slug_format CHECK (slug ~ '^[a-z0-9][a-z0-9-]{1,62}$')
);

CREATE TRIGGER tenants_touch BEFORE UPDATE ON tenants
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ---------------------------------------------------------------------------
-- users — console operators, distinct from enrolled devices
-- ---------------------------------------------------------------------------

CREATE TABLE users (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    email           citext NOT NULL,
    password_hash   text   NOT NULL,
    role            user_role NOT NULL DEFAULT 'viewer',
    is_active       boolean NOT NULL DEFAULT true,
    last_login_at   timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),

    CONSTRAINT users_email_unique_per_tenant UNIQUE (tenant_id, email)
);

CREATE INDEX users_tenant_idx ON users (tenant_id) WHERE is_active;

CREATE TRIGGER users_touch BEFORE UPDATE ON users
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ---------------------------------------------------------------------------
-- enrollment_tokens — single-use codes exchanged for a device credential
-- ---------------------------------------------------------------------------

CREATE TABLE enrollment_tokens (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    -- SHA-256 of the code; the plaintext is shown to the operator once.
    code_hash       bytea NOT NULL UNIQUE,
    created_by      uuid REFERENCES users(id) ON DELETE SET NULL,
    max_uses        integer NOT NULL DEFAULT 1,
    use_count       integer NOT NULL DEFAULT 0,
    expires_at      timestamptz NOT NULL,
    revoked_at      timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),

    CONSTRAINT enrollment_tokens_uses_sane CHECK (use_count >= 0 AND use_count <= max_uses)
);

CREATE INDEX enrollment_tokens_tenant_idx ON enrollment_tokens (tenant_id, expires_at DESC);

-- ---------------------------------------------------------------------------
-- devices
-- ---------------------------------------------------------------------------

CREATE TABLE devices (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id           uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    -- Salted hash of the hardware identifier. Raw device identifiers are never
    -- persisted: they are regulated personal data in most target jurisdictions.
    fingerprint_hash    bytea NOT NULL,
    label               text,
    status              device_status NOT NULL DEFAULT 'pending',

    manufacturer        text,
    model               text,
    os_version          text,
    sdk_int             integer,
    client_version      text,

    last_heartbeat_at   timestamptz,
    last_seen_ip        inet,
    battery_pct         smallint,
    -- Incremented to revoke outstanding JWTs for this device alone.
    token_version       integer NOT NULL DEFAULT 1,

    enrolled_at         timestamptz NOT NULL DEFAULT now(),
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),

    CONSTRAINT devices_fingerprint_unique_per_tenant UNIQUE (tenant_id, fingerprint_hash),
    CONSTRAINT devices_battery_range CHECK (battery_pct IS NULL OR battery_pct BETWEEN 0 AND 100),
    CONSTRAINT devices_sdk_sane CHECK (sdk_int IS NULL OR sdk_int BETWEEN 21 AND 100)
);

CREATE INDEX devices_tenant_status_idx    ON devices (tenant_id, status);
CREATE INDEX devices_heartbeat_idx        ON devices (last_heartbeat_at DESC NULLS LAST)
    WHERE status = 'active';

CREATE TRIGGER devices_touch BEFORE UPDATE ON devices
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ---------------------------------------------------------------------------
-- licensing_seats
-- ---------------------------------------------------------------------------

CREATE TABLE licensing_seats (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    device_id       uuid REFERENCES devices(id) ON DELETE SET NULL,
    state           seat_state NOT NULL DEFAULT 'reserved',
    assigned_at     timestamptz,
    released_at     timestamptz,
    expires_at      timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),

    CONSTRAINT seats_occupied_when_active
        CHECK (state <> 'active' OR device_id IS NOT NULL),
    CONSTRAINT seats_released_after_assigned
        CHECK (released_at IS NULL OR assigned_at IS NULL OR released_at >= assigned_at)
);

-- A device may hold at most one live seat; a seat may bind at most one device.
CREATE UNIQUE INDEX seats_one_live_per_device
    ON licensing_seats (device_id)
    WHERE state IN ('reserved', 'active') AND device_id IS NOT NULL;

CREATE INDEX seats_tenant_state_idx ON licensing_seats (tenant_id, state);

CREATE TRIGGER licensing_seats_touch BEFORE UPDATE ON licensing_seats
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- Enforce seat_limit inside the database so concurrent enrollments cannot
-- oversubscribe a tenant by racing an application-level count.
CREATE OR REPLACE FUNCTION enforce_seat_limit() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    live_seats integer;
    allowed    integer;
BEGIN
    IF NEW.state NOT IN ('reserved', 'active') THEN
        RETURN NEW;
    END IF;

    SELECT seat_limit INTO allowed
      FROM tenants WHERE id = NEW.tenant_id FOR UPDATE;

    SELECT count(*) INTO live_seats
      FROM licensing_seats
     WHERE tenant_id = NEW.tenant_id
       AND state IN ('reserved', 'active')
       AND id <> NEW.id;

    IF live_seats + 1 > allowed THEN
        RAISE EXCEPTION 'seat limit exceeded for tenant % (limit %)', NEW.tenant_id, allowed
            USING ERRCODE = 'check_violation';
    END IF;

    RETURN NEW;
END;
$$;

CREATE TRIGGER licensing_seats_limit
    BEFORE INSERT OR UPDATE OF state, tenant_id ON licensing_seats
    FOR EACH ROW EXECUTE FUNCTION enforce_seat_limit();

-- ---------------------------------------------------------------------------
-- automation_tasks — the dispatchable unit of work
-- ---------------------------------------------------------------------------

CREATE TABLE automation_tasks (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id           uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    created_by          uuid REFERENCES users(id) ON DELETE SET NULL,

    name                text NOT NULL,
    -- Package of the app under test. Validated against the tenant's registered
    -- owned/authorised packages before a task may leave 'draft'.
    target_package      text NOT NULL,
    -- Instrumentation runner arguments, assertions, fixtures.
    spec                jsonb NOT NULL DEFAULT '{}'::jsonb,

    state               task_state NOT NULL DEFAULT 'draft',
    priority            smallint NOT NULL DEFAULT 100,

    -- Null pins nothing; set to require a specific device.
    target_device_id    uuid REFERENCES devices(id) ON DELETE SET NULL,
    leased_by_device_id uuid REFERENCES devices(id) ON DELETE SET NULL,
    lease_expires_at    timestamptz,

    attempt_count       integer NOT NULL DEFAULT 0,
    max_attempts        integer NOT NULL DEFAULT 3,
    timeout_seconds     integer NOT NULL DEFAULT 900,
    scheduled_for       timestamptz,

    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),

    CONSTRAINT tasks_priority_range   CHECK (priority BETWEEN 0 AND 1000),
    CONSTRAINT tasks_attempts_sane    CHECK (attempt_count >= 0 AND max_attempts >= 1),
    CONSTRAINT tasks_timeout_sane     CHECK (timeout_seconds BETWEEN 10 AND 86400),
    CONSTRAINT tasks_package_format   CHECK (target_package ~ '^[a-zA-Z][a-zA-Z0-9_]*(\.[a-zA-Z][a-zA-Z0-9_]*)+$'),
    CONSTRAINT tasks_lease_coherent
        CHECK ((state = 'leased') = (leased_by_device_id IS NOT NULL AND lease_expires_at IS NOT NULL))
);

-- Drives the dispatch query; partial so the index stays small as history grows.
CREATE INDEX tasks_dispatch_idx
    ON automation_tasks (tenant_id, priority DESC, created_at)
    WHERE state = 'queued';

CREATE INDEX tasks_lease_reaper_idx
    ON automation_tasks (lease_expires_at)
    WHERE state = 'leased';

CREATE INDEX tasks_tenant_state_idx ON automation_tasks (tenant_id, state, created_at DESC);

CREATE TRIGGER automation_tasks_touch BEFORE UPDATE ON automation_tasks
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ---------------------------------------------------------------------------
-- task_runs — one row per attempt, so retries keep independent history
-- ---------------------------------------------------------------------------

CREATE TABLE task_runs (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    task_id         uuid NOT NULL REFERENCES automation_tasks(id) ON DELETE CASCADE,
    device_id       uuid NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    attempt         integer NOT NULL,
    outcome         run_outcome,
    started_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz,
    assertions_passed integer NOT NULL DEFAULT 0,
    assertions_failed integer NOT NULL DEFAULT 0,
    summary         jsonb NOT NULL DEFAULT '{}'::jsonb,

    CONSTRAINT task_runs_attempt_unique UNIQUE (task_id, attempt),
    CONSTRAINT task_runs_finish_after_start
        CHECK (finished_at IS NULL OR finished_at >= started_at)
);

CREATE INDEX task_runs_task_idx   ON task_runs (task_id, attempt DESC);
CREATE INDEX task_runs_device_idx ON task_runs (device_id, started_at DESC);

-- ---------------------------------------------------------------------------
-- execution_logs — high-volume append-only stream, partitioned monthly
-- ---------------------------------------------------------------------------

CREATE TABLE execution_logs (
    id              bigint GENERATED ALWAYS AS IDENTITY,
    tenant_id       uuid NOT NULL,
    device_id       uuid,
    task_id         uuid,
    run_id          uuid,
    level           log_level NOT NULL DEFAULT 'info',
    message         text NOT NULL,
    payload         jsonb NOT NULL DEFAULT '{}'::jsonb,
    -- Client-supplied; used to collapse duplicates from at-least-once delivery.
    client_seq      bigint,
    observed_at     timestamptz NOT NULL,
    received_at     timestamptz NOT NULL DEFAULT now(),

    PRIMARY KEY (id, observed_at)
) PARTITION BY RANGE (observed_at);

CREATE INDEX execution_logs_tenant_time_idx ON execution_logs (tenant_id, observed_at DESC);
CREATE INDEX execution_logs_run_idx         ON execution_logs (run_id, observed_at)
    WHERE run_id IS NOT NULL;
CREATE INDEX execution_logs_level_idx       ON execution_logs (tenant_id, level, observed_at DESC)
    WHERE level IN ('warn', 'error', 'fatal');

CREATE UNIQUE INDEX execution_logs_dedup_idx
    ON execution_logs (device_id, client_seq, observed_at)
    WHERE device_id IS NOT NULL AND client_seq IS NOT NULL;

-- Catch-all so an ingest never fails for a missing partition.
CREATE TABLE execution_logs_default PARTITION OF execution_logs DEFAULT;

CREATE TABLE execution_logs_2026_07 PARTITION OF execution_logs
    FOR VALUES FROM ('2026-07-01') TO ('2026-08-01');
CREATE TABLE execution_logs_2026_08 PARTITION OF execution_logs
    FOR VALUES FROM ('2026-08-01') TO ('2026-09-01');
CREATE TABLE execution_logs_2026_09 PARTITION OF execution_logs
    FOR VALUES FROM ('2026-09-01') TO ('2026-10-01');

CREATE OR REPLACE FUNCTION ensure_log_partition(for_month date) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    start_at date := date_trunc('month', for_month)::date;
    end_at   date := (date_trunc('month', for_month) + interval '1 month')::date;
    part     text := format('execution_logs_%s', to_char(start_at, 'YYYY_MM'));
BEGIN
    IF to_regclass(part) IS NULL THEN
        EXECUTE format(
            'CREATE TABLE %I PARTITION OF execution_logs FOR VALUES FROM (%L) TO (%L)',
            part, start_at, end_at);
    END IF;
END;
$$;

COMMIT;
