-- Restricts which app packages a tenant may dispatch tasks against.
-- A task targeting an unregistered package cannot leave 'draft'.

BEGIN;

CREATE TYPE authorization_basis AS ENUM ('first_party', 'contracted', 'internal_build');

CREATE TABLE authorized_packages (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    package_name    text NOT NULL,
    basis           authorization_basis NOT NULL,
    -- Free-text pointer to the contract, Play Console org, or internal ticket
    -- that establishes the tenant's right to drive this package.
    evidence_ref    text NOT NULL,
    approved_by     uuid REFERENCES users(id) ON DELETE SET NULL,
    approved_at     timestamptz NOT NULL DEFAULT now(),
    expires_at      timestamptz,
    revoked_at      timestamptz,

    CONSTRAINT authorized_packages_unique UNIQUE (tenant_id, package_name),
    CONSTRAINT authorized_packages_evidence_present CHECK (length(btrim(evidence_ref)) > 0),
    CONSTRAINT authorized_packages_format
        CHECK (package_name ~ '^[a-zA-Z][a-zA-Z0-9_]*(\.[a-zA-Z][a-zA-Z0-9_]*)+$')
);

CREATE INDEX authorized_packages_lookup_idx
    ON authorized_packages (tenant_id, package_name)
    WHERE revoked_at IS NULL;

CREATE OR REPLACE FUNCTION assert_package_authorized() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.state = 'draft' THEN
        RETURN NEW;
    END IF;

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

CREATE TRIGGER automation_tasks_package_authorized
    BEFORE INSERT OR UPDATE OF state, target_package ON automation_tasks
    FOR EACH ROW EXECUTE FUNCTION assert_package_authorized();

COMMIT;
