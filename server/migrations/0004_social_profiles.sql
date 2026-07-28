-- Multi-account social profile management, scheduling queue, and inbox.
--
-- Token storage uses app-level envelope encryption: a per-row data key (DEK)
-- encrypts the token, and the DEK is itself wrapped by a master key (KEK) held
-- outside the database. Postgres only ever sees ciphertext, so a database dump
-- or a compromised Neon role discloses nothing without the KEK.

BEGIN;

CREATE TYPE platform_type AS ENUM (
    'META_PAGE',
    'INSTAGRAM_BUSINESS',
    'TIKTOK_CREATOR',
    'YOUTUBE_CHANNEL',
    'LINKEDIN_PAGE'
);

-- Richer than ACTIVE/EXPIRED: 'expired' is recoverable by refresh, whereas
-- 'needs_reauth' and 'revoked' require the owner to re-consent. Collapsing
-- them would make the UI unable to tell the operator what to actually do.
CREATE TYPE profile_status AS ENUM (
    'active',
    'expiring_soon',
    'expired',
    'needs_reauth',
    'revoked',
    'disabled'
);

CREATE TYPE delivery_status AS ENUM (
    'pending', 'processing', 'success', 'failed', 'cancelled'
);

CREATE TYPE interaction_type AS ENUM ('comment', 'message', 'mention', 'review');

-- ---------------------------------------------------------------------------
-- social_profiles
-- ---------------------------------------------------------------------------

CREATE TABLE social_profiles (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id           uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    profile_name        text NOT NULL,
    platform            platform_type NOT NULL,
    -- Platform-side identifier (Meta page id, YouTube channel id, ...).
    external_id         text NOT NULL,
    status              profile_status NOT NULL DEFAULT 'needs_reauth',
    -- IANA zone; scheduling is expressed in the brand's local time and
    -- converted at enqueue, so DST shifts do not move published slots.
    timezone            text NOT NULL DEFAULT 'UTC',
    avatar_url          text,
    connected_by        uuid REFERENCES users(id) ON DELETE SET NULL,
    connected_at        timestamptz NOT NULL DEFAULT now(),
    last_synced_at      timestamptz,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),

    CONSTRAINT social_profiles_unique UNIQUE (tenant_id, platform, external_id),
    CONSTRAINT social_profiles_name_present CHECK (length(btrim(profile_name)) > 0)
);

CREATE INDEX social_profiles_tenant_idx ON social_profiles (tenant_id, status);

CREATE TRIGGER social_profiles_touch BEFORE UPDATE ON social_profiles
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ---------------------------------------------------------------------------
-- api_credentials
-- ---------------------------------------------------------------------------

CREATE TABLE api_credentials (
    id                      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    profile_id              uuid NOT NULL REFERENCES social_profiles(id) ON DELETE CASCADE,
    tenant_id               uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,

    -- AES-256-GCM. Nonce is stored beside the ciphertext; the GCM tag is
    -- appended to the ciphertext by the library.
    access_token_ct         bytea NOT NULL,
    access_token_nonce      bytea NOT NULL,
    refresh_token_ct        bytea,
    refresh_token_nonce     bytea,

    -- Per-row data key, wrapped by the master key identified by kek_id.
    -- Rotating the KEK means rewrapping DEKs, not re-encrypting tokens.
    wrapped_dek             bytea NOT NULL,
    dek_nonce               bytea NOT NULL,
    kek_id                  text  NOT NULL DEFAULT 'v1',

    granted_scopes          text[] NOT NULL DEFAULT '{}',
    token_expires_at        timestamptz,
    last_refreshed_at       timestamptz,
    refresh_failure_count   integer NOT NULL DEFAULT 0,
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now(),

    -- One live credential per profile; rotation replaces the row.
    CONSTRAINT api_credentials_one_per_profile UNIQUE (profile_id),
    CONSTRAINT api_credentials_nonce_len CHECK (
        octet_length(access_token_nonce) = 12 AND octet_length(dek_nonce) = 12),
    CONSTRAINT api_credentials_refresh_paired CHECK (
        (refresh_token_ct IS NULL) = (refresh_token_nonce IS NULL)),
    CONSTRAINT api_credentials_failures_sane CHECK (refresh_failure_count >= 0)
);

CREATE INDEX api_credentials_expiry_idx ON api_credentials (token_expires_at)
    WHERE token_expires_at IS NOT NULL;

CREATE TRIGGER api_credentials_touch BEFORE UPDATE ON api_credentials
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- Derives profile status from token health so the UI indicator cannot drift
-- out of sync with the credential it describes.
CREATE OR REPLACE FUNCTION sync_profile_token_status() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    new_status profile_status;
BEGIN
    IF NEW.token_expires_at IS NULL THEN
        new_status := 'active';
    ELSIF NEW.token_expires_at <= now() THEN
        new_status := 'expired';
    ELSIF NEW.token_expires_at <= now() + interval '7 days' THEN
        new_status := 'expiring_soon';
    ELSE
        new_status := 'active';
    END IF;

    IF NEW.refresh_failure_count >= 3 THEN
        new_status := 'needs_reauth';
    END IF;

    UPDATE social_profiles
       SET status = new_status
     WHERE id = NEW.profile_id
       AND status NOT IN ('revoked', 'disabled');

    RETURN NEW;
END;
$$;

CREATE TRIGGER api_credentials_sync_status
    AFTER INSERT OR UPDATE OF token_expires_at, refresh_failure_count ON api_credentials
    FOR EACH ROW EXECUTE FUNCTION sync_profile_token_status();

-- ---------------------------------------------------------------------------
-- content_queue
-- ---------------------------------------------------------------------------

CREATE TABLE content_queue (
    id                      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id               uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    profile_id              uuid NOT NULL REFERENCES social_profiles(id) ON DELETE CASCADE,

    post_body_text          text NOT NULL,
    -- Object storage key (S3/R2). Media is streamed at publish time rather
    -- than held in the database.
    media_object_key        text,
    media_mime_type         text,
    media_bytes             bigint,

    scheduled_publish_time  timestamptz NOT NULL,
    delivery_status         delivery_status NOT NULL DEFAULT 'pending',

    -- Worker lease, same pattern as automation_tasks: a crashed worker's
    -- claim expires and the row becomes eligible again.
    leased_until            timestamptz,
    leased_by               text,
    attempt_count           integer NOT NULL DEFAULT 0,
    max_attempts            integer NOT NULL DEFAULT 3,

    -- Guards against double-publishing when the process dies after the
    -- platform accepted the post but before the row was marked success.
    idempotency_key         uuid NOT NULL DEFAULT gen_random_uuid(),
    external_post_id        text,
    last_error              text,

    created_by              uuid REFERENCES users(id) ON DELETE SET NULL,
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now(),
    published_at            timestamptz,

    CONSTRAINT content_queue_body_present CHECK (length(btrim(post_body_text)) > 0),
    CONSTRAINT content_queue_attempts_sane
        CHECK (attempt_count >= 0 AND max_attempts >= 1),
    CONSTRAINT content_queue_idempotency_unique UNIQUE (idempotency_key),
    CONSTRAINT content_queue_media_paired CHECK (
        (media_object_key IS NULL) = (media_mime_type IS NULL)),
    CONSTRAINT content_queue_lease_coherent CHECK (
        (delivery_status = 'processing') = (leased_until IS NOT NULL)),
    CONSTRAINT content_queue_success_has_id CHECK (
        delivery_status <> 'success' OR external_post_id IS NOT NULL)
);

CREATE INDEX content_queue_due_idx
    ON content_queue (scheduled_publish_time)
    WHERE delivery_status = 'pending';

CREATE INDEX content_queue_reaper_idx ON content_queue (leased_until)
    WHERE delivery_status = 'processing';

CREATE INDEX content_queue_tenant_idx
    ON content_queue (tenant_id, scheduled_publish_time DESC);

CREATE TRIGGER content_queue_touch BEFORE UPDATE ON content_queue
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- Publishing through a profile whose credential is dead would burn an attempt
-- and produce a misleading platform error, so refuse at enqueue time.
CREATE OR REPLACE FUNCTION assert_profile_publishable() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    st profile_status;
BEGIN
    IF NEW.delivery_status <> 'pending' THEN
        RETURN NEW;
    END IF;

    SELECT status INTO st FROM social_profiles
     WHERE id = NEW.profile_id AND tenant_id = NEW.tenant_id;

    IF st IS NULL THEN
        RAISE EXCEPTION 'profile % not found for tenant %', NEW.profile_id, NEW.tenant_id
            USING ERRCODE = 'check_violation';
    END IF;

    IF st IN ('revoked', 'disabled', 'needs_reauth') THEN
        RAISE EXCEPTION 'profile % is % and cannot accept scheduled posts',
            NEW.profile_id, st USING ERRCODE = 'check_violation';
    END IF;

    RETURN NEW;
END;
$$;

CREATE TRIGGER content_queue_profile_publishable
    BEFORE INSERT OR UPDATE OF profile_id, delivery_status ON content_queue
    FOR EACH ROW EXECUTE FUNCTION assert_profile_publishable();

-- ---------------------------------------------------------------------------
-- incoming_interactions
-- ---------------------------------------------------------------------------

CREATE TABLE incoming_interactions (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id           uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    profile_id          uuid NOT NULL REFERENCES social_profiles(id) ON DELETE CASCADE,

    external_item_id    text NOT NULL,
    kind                interaction_type NOT NULL DEFAULT 'comment',
    author_name         text NOT NULL,
    -- Platform user id, retained for threading. Author display names are
    -- personal data: purge with the parent row, never copy elsewhere.
    author_external_id  text,
    message_content     text NOT NULL,
    parent_external_id  text,

    received_at         timestamptz NOT NULL,
    ingested_at         timestamptz NOT NULL DEFAULT now(),

    replied_at          timestamptz,
    replied_by          uuid REFERENCES users(id) ON DELETE SET NULL,
    reply_external_id   text,
    reply_text          text,
    is_hidden           boolean NOT NULL DEFAULT false,

    -- Webhooks redeliver; ingestion must be idempotent.
    CONSTRAINT incoming_interactions_unique UNIQUE (profile_id, external_item_id),
    CONSTRAINT incoming_interactions_reply_coherent CHECK (
        (replied_at IS NULL) = (reply_external_id IS NULL))
);

-- Drives the inbox: unreplied items, oldest first.
CREATE INDEX incoming_interactions_unreplied_idx
    ON incoming_interactions (tenant_id, received_at)
    WHERE replied_at IS NULL AND NOT is_hidden;

CREATE INDEX incoming_interactions_profile_idx
    ON incoming_interactions (profile_id, received_at DESC);

-- ---------------------------------------------------------------------------
-- platform_admins — super admin, scoped to platform operations only
-- ---------------------------------------------------------------------------
-- Deliberately a separate table from `users`, not a role on it. A platform
-- admin has no tenant_id and therefore no row-level path to tenant content:
-- social_profiles, content_queue, and incoming_interactions are all reached
-- by tenant_id, which this principal does not carry.

CREATE TABLE platform_admins (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email           citext NOT NULL UNIQUE,
    password_hash   text NOT NULL,
    display_name    text NOT NULL,
    is_active       boolean NOT NULL DEFAULT true,
    last_login_at   timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now()
);

-- Every privileged action is recorded. Append-only by convention; grant no
-- UPDATE or DELETE on this table to the application role.
CREATE TABLE platform_audit_log (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    admin_id        uuid REFERENCES platform_admins(id) ON DELETE SET NULL,
    action          text NOT NULL,
    target_tenant   uuid,
    detail          jsonb NOT NULL DEFAULT '{}'::jsonb,
    source_ip       inet,
    occurred_at     timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX platform_audit_log_admin_idx ON platform_audit_log (admin_id, occurred_at DESC);
CREATE INDEX platform_audit_log_tenant_idx ON platform_audit_log (target_tenant, occurred_at DESC)
    WHERE target_tenant IS NOT NULL;

COMMIT;
