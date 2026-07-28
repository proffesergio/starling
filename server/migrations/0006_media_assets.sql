-- Media asset registry.
--
-- The console uploads bytes directly to object storage with a presigned PUT,
-- so media never transits the API. This table is the record of what was
-- promised, what actually landed, and which tenant owns it — without it an
-- object key on content_queue would be an unvalidated caller-supplied string.

BEGIN;

CREATE TYPE media_state AS ENUM ('pending', 'uploaded', 'failed', 'expired');

CREATE TABLE media_assets (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    -- Storage key. Always tenant-prefixed so a key from one tenant can never
    -- address another tenant's object even if it leaks.
    object_key      text NOT NULL UNIQUE,
    state           media_state NOT NULL DEFAULT 'pending',
    mime_type       text NOT NULL,
    declared_bytes  bigint,
    actual_bytes    bigint,
    original_name   text,
    uploaded_by     uuid REFERENCES users(id) ON DELETE SET NULL,
    upload_expires_at timestamptz NOT NULL,
    uploaded_at     timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),

    CONSTRAINT media_assets_key_tenant_prefixed
        CHECK (object_key LIKE ('t/' || tenant_id::text || '/%')),
    CONSTRAINT media_assets_mime_supported
        CHECK (mime_type IN ('image/jpeg', 'image/png', 'image/webp', 'video/mp4')),
    CONSTRAINT media_assets_size_sane
        CHECK (declared_bytes IS NULL OR declared_bytes BETWEEN 1 AND 1073741824),
    CONSTRAINT media_assets_uploaded_has_time
        CHECK ((state = 'uploaded') = (uploaded_at IS NOT NULL))
);

CREATE INDEX media_assets_tenant_idx ON media_assets (tenant_id, created_at DESC);
CREATE INDEX media_assets_gc_idx ON media_assets (upload_expires_at)
    WHERE state = 'pending';

-- Link the queue to the registry rather than trusting a free-text key.
ALTER TABLE content_queue
    ADD COLUMN media_asset_id uuid REFERENCES media_assets(id) ON DELETE SET NULL;

CREATE INDEX content_queue_media_idx ON content_queue (media_asset_id)
    WHERE media_asset_id IS NOT NULL;

-- A post may only reference media that finished uploading and belongs to the
-- same tenant. Without this a queued post could point at a half-uploaded
-- object and fail at publish time, or at another tenant's asset.
CREATE OR REPLACE FUNCTION assert_media_usable() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    m_state  media_state;
    m_tenant uuid;
    m_key    text;
    m_mime   text;
BEGIN
    IF NEW.media_asset_id IS NULL THEN
        RETURN NEW;
    END IF;

    SELECT state, tenant_id, object_key, mime_type
      INTO m_state, m_tenant, m_key, m_mime
      FROM media_assets WHERE id = NEW.media_asset_id;

    IF m_state IS NULL THEN
        RAISE EXCEPTION 'media asset % not found', NEW.media_asset_id
            USING ERRCODE = 'check_violation';
    END IF;
    IF m_tenant <> NEW.tenant_id THEN
        RAISE EXCEPTION 'media asset % belongs to another tenant', NEW.media_asset_id
            USING ERRCODE = 'check_violation';
    END IF;
    IF m_state <> 'uploaded' THEN
        RAISE EXCEPTION 'media asset % is %, not uploaded', NEW.media_asset_id, m_state
            USING ERRCODE = 'check_violation';
    END IF;

    -- Keep the denormalised columns authoritative so the publisher never has
    -- to join to find out what it is sending.
    NEW.media_object_key := m_key;
    NEW.media_mime_type  := m_mime;
    RETURN NEW;
END;
$$;

CREATE TRIGGER content_queue_media_usable
    BEFORE INSERT OR UPDATE OF media_asset_id ON content_queue
    FOR EACH ROW EXECUTE FUNCTION assert_media_usable();

COMMIT;
