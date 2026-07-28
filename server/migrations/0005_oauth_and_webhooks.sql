-- OAuth connect flow state and webhook delivery ledger.

BEGIN;

-- ---------------------------------------------------------------------------
-- oauth_states — CSRF protection for the authorisation redirect
-- ---------------------------------------------------------------------------
-- The `state` parameter is the only thing preventing an attacker from tricking
-- an operator into attaching the attacker's page to the operator's tenant.
-- Rows are single-use and short-lived.

CREATE TABLE oauth_states (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    initiated_by    uuid REFERENCES users(id) ON DELETE SET NULL,
    -- SHA-256 of the state nonce; the plaintext only ever exists in the
    -- redirect URL, so a leaked database cannot be used to forge a callback.
    state_hash      bytea NOT NULL UNIQUE,
    platform        platform_type NOT NULL,
    redirect_uri    text NOT NULL,
    requested_scopes text[] NOT NULL DEFAULT '{}',
    consumed_at     timestamptz,
    expires_at      timestamptz NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),

    CONSTRAINT oauth_states_hash_len CHECK (octet_length(state_hash) = 32)
);

CREATE INDEX oauth_states_expiry_idx ON oauth_states (expires_at)
    WHERE consumed_at IS NULL;

-- ---------------------------------------------------------------------------
-- webhook_deliveries — append-only ledger of inbound platform callbacks
-- ---------------------------------------------------------------------------
-- Kept separate from incoming_interactions so a malformed or unverified
-- delivery is still recorded for debugging without polluting the inbox.

CREATE TYPE webhook_outcome AS ENUM (
    'accepted', 'duplicate', 'bad_signature', 'unknown_profile', 'malformed', 'ignored'
);

CREATE TABLE webhook_deliveries (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    platform        platform_type NOT NULL,
    -- Null when the signature failed or the page maps to no known profile.
    tenant_id       uuid REFERENCES tenants(id) ON DELETE CASCADE,
    profile_id      uuid REFERENCES social_profiles(id) ON DELETE CASCADE,
    external_page_id text,
    outcome         webhook_outcome NOT NULL,
    entries_seen    integer NOT NULL DEFAULT 0,
    entries_stored  integer NOT NULL DEFAULT 0,
    detail          text,
    received_at     timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX webhook_deliveries_time_idx ON webhook_deliveries (received_at DESC);
CREATE INDEX webhook_deliveries_outcome_idx ON webhook_deliveries (outcome, received_at DESC)
    WHERE outcome <> 'accepted';

COMMIT;
