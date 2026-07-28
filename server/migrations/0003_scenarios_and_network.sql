-- Scenario registry and declared network egress.
--
-- Design note: tasks reference a *registered scenario* compiled into a test
-- APK, not a server-supplied interaction script. The server chooses which
-- scenario runs and with what parameters; it cannot invent new UI interactions.
-- This is what keeps the client from being repointable at an arbitrary app by
-- changing a server payload.

BEGIN;

-- ---------------------------------------------------------------------------
-- test_bundles — an uploaded instrumentation APK
-- ---------------------------------------------------------------------------

CREATE TABLE test_bundles (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id           uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    -- The app under test; must be authorised for the tenant.
    target_package      text NOT NULL,
    -- The instrumentation APK's own package + runner class.
    test_package        text NOT NULL,
    runner_class        text NOT NULL DEFAULT 'androidx.test.runner.AndroidJUnitRunner',
    version_name        text NOT NULL,
    -- SHA-256 of the uploaded APK; clients verify before install.
    artifact_sha256     bytea NOT NULL,
    artifact_uri        text NOT NULL,
    -- Espresso bundles are signing-key-bound to the target and so cannot drive
    -- a foreign app. UiAutomator bundles can, and need stricter review.
    uses_uiautomator    boolean NOT NULL DEFAULT false,
    uploaded_by         uuid REFERENCES users(id) ON DELETE SET NULL,
    created_at          timestamptz NOT NULL DEFAULT now(),
    retired_at          timestamptz,

    CONSTRAINT test_bundles_unique UNIQUE (tenant_id, test_package, version_name),
    CONSTRAINT test_bundles_sha_len CHECK (octet_length(artifact_sha256) = 32),
    CONSTRAINT test_bundles_pkg_format
        CHECK (target_package ~ '^[a-zA-Z][a-zA-Z0-9_]*(\.[a-zA-Z][a-zA-Z0-9_]*)+$'
           AND test_package   ~ '^[a-zA-Z][a-zA-Z0-9_]*(\.[a-zA-Z][a-zA-Z0-9_]*)+$')
);

CREATE INDEX test_bundles_tenant_idx ON test_bundles (tenant_id, target_package)
    WHERE retired_at IS NULL;

-- ---------------------------------------------------------------------------
-- scenarios — one runnable test class/method within a bundle
-- ---------------------------------------------------------------------------

CREATE TABLE scenarios (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id           uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    bundle_id           uuid NOT NULL REFERENCES test_bundles(id) ON DELETE CASCADE,
    -- Stable operator-facing key, e.g. 'checkout.guest_card_declined'.
    key                 text NOT NULL,
    display_name        text NOT NULL,
    -- Fully-qualified '#'-separated JUnit target, e.g.
    -- 'com.acme.test.CheckoutTest#guestCardDeclined'.
    junit_target        text NOT NULL,
    -- JSON Schema for accepted parameters; task specs are validated against it.
    parameter_schema    jsonb NOT NULL DEFAULT '{"type":"object"}'::jsonb,
    expected_duration_seconds integer,
    is_enabled          boolean NOT NULL DEFAULT true,
    created_at          timestamptz NOT NULL DEFAULT now(),

    CONSTRAINT scenarios_key_unique UNIQUE (tenant_id, key),
    CONSTRAINT scenarios_key_format CHECK (key ~ '^[a-z0-9][a-z0-9_.-]{1,126}$'),
    CONSTRAINT scenarios_junit_format CHECK (junit_target ~ '^[A-Za-z][A-Za-z0-9_.]*(#[A-Za-z][A-Za-z0-9_]*)?$'),
    CONSTRAINT scenarios_duration_sane
        CHECK (expected_duration_seconds IS NULL OR expected_duration_seconds BETWEEN 1 AND 86400)
);

CREATE INDEX scenarios_bundle_idx ON scenarios (bundle_id) WHERE is_enabled;

-- ---------------------------------------------------------------------------
-- network_profiles — declared static egress
-- ---------------------------------------------------------------------------
-- Deliberately NOT a rotating pool. Each profile is a named, justified, static
-- egress used to verify geo-routing or proxy compatibility. Assigning distinct
-- per-device egress to make fleet devices appear unrelated to a third-party
-- service is out of scope for this platform.

CREATE TABLE network_profiles (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    name            text NOT NULL,
    -- Why this egress exists: 'geo_routing_test', 'corporate_proxy',
    -- 'cdn_validation', 'captive_portal_test'.
    purpose         text NOT NULL,
    -- Static host:port of a proxy the tenant operates or contracts directly.
    proxy_host      text,
    proxy_port      integer,
    -- Informational: expected egress country for assertion in geo tests.
    egress_country  char(2),
    is_enabled      boolean NOT NULL DEFAULT true,
    created_at      timestamptz NOT NULL DEFAULT now(),

    CONSTRAINT network_profiles_unique UNIQUE (tenant_id, name),
    CONSTRAINT network_profiles_purpose_present CHECK (length(btrim(purpose)) > 0),
    CONSTRAINT network_profiles_port_range
        CHECK (proxy_port IS NULL OR proxy_port BETWEEN 1 AND 65535),
    CONSTRAINT network_profiles_proxy_paired
        CHECK ((proxy_host IS NULL) = (proxy_port IS NULL))
);

ALTER TABLE devices
    ADD COLUMN network_profile_id uuid REFERENCES network_profiles(id) ON DELETE SET NULL;

-- ---------------------------------------------------------------------------
-- Rewire automation_tasks onto the scenario registry
-- ---------------------------------------------------------------------------

ALTER TABLE automation_tasks
    ADD COLUMN scenario_id uuid REFERENCES scenarios(id) ON DELETE RESTRICT;

-- A dispatchable task must name a registered scenario. Only drafts may omit it.
ALTER TABLE automation_tasks
    ADD CONSTRAINT tasks_scenario_required_when_dispatchable
    CHECK (state = 'draft' OR scenario_id IS NOT NULL);

CREATE INDEX tasks_scenario_idx ON automation_tasks (scenario_id)
    WHERE scenario_id IS NOT NULL;

-- The scenario's bundle target must agree with the task's target_package, and
-- both must stay inside the same tenant. Without this a task could name a
-- tenant-authorised package while pointing at a scenario built for another app.
CREATE OR REPLACE FUNCTION assert_scenario_coherent() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    bundle_target text;
    bundle_tenant uuid;
BEGIN
    IF NEW.scenario_id IS NULL THEN
        RETURN NEW;
    END IF;

    SELECT b.target_package, b.tenant_id
      INTO bundle_target, bundle_tenant
      FROM scenarios s JOIN test_bundles b ON b.id = s.bundle_id
     WHERE s.id = NEW.scenario_id AND s.is_enabled;

    IF bundle_target IS NULL THEN
        RAISE EXCEPTION 'scenario % is unknown or disabled', NEW.scenario_id
            USING ERRCODE = 'check_violation';
    END IF;

    IF bundle_tenant <> NEW.tenant_id THEN
        RAISE EXCEPTION 'scenario % belongs to another tenant', NEW.scenario_id
            USING ERRCODE = 'check_violation';
    END IF;

    IF bundle_target <> NEW.target_package THEN
        RAISE EXCEPTION
            'scenario targets % but task targets %', bundle_target, NEW.target_package
            USING ERRCODE = 'check_violation';
    END IF;

    RETURN NEW;
END;
$$;

CREATE TRIGGER automation_tasks_scenario_coherent
    BEFORE INSERT OR UPDATE OF scenario_id, target_package, state ON automation_tasks
    FOR EACH ROW EXECUTE FUNCTION assert_scenario_coherent();

-- Bundles are themselves subject to the package authorisation gate.
CREATE OR REPLACE FUNCTION assert_bundle_package_authorized() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1 FROM authorized_packages
     WHERE tenant_id = NEW.tenant_id
       AND package_name = NEW.target_package
       AND revoked_at IS NULL
       AND (expires_at IS NULL OR expires_at > now());

    IF NOT FOUND THEN
        RAISE EXCEPTION
            'package % is not authorised for tenant %', NEW.target_package, NEW.tenant_id
            USING ERRCODE = 'check_violation';
    END IF;

    RETURN NEW;
END;
$$;

CREATE TRIGGER test_bundles_package_authorized
    BEFORE INSERT OR UPDATE OF target_package ON test_bundles
    FOR EACH ROW EXECUTE FUNCTION assert_bundle_package_authorized();

COMMIT;
