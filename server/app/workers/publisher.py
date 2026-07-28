"""Server-side scheduled-post publisher.

Leases due rows from ``content_queue``, decrypts the profile's credential, and
publishes through the social gateway. Runs in the API process as a background
task; the lease design means several replicas may run concurrently without
double-publishing.

Deliberately server-side. Publishing from fleet devices would mean N handsets
posting independently under N network paths, which is the pattern platform
automation policy exists to stop, and it makes delivery depend on a phone
being awake.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import uuid
from datetime import UTC, datetime

from ..crypto import CryptoError, SealedToken, TokenCipher
from ..db import Database
from ..gateway import GatewayError, PageCredential, SocialMediaGateway

log = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 30
LEASE_SECONDS = 300
BATCH_SIZE = 10

# Publishes at most this far past the scheduled slot. A post that missed its
# window by hours is usually stale and better surfaced than sent late.
MAX_LATENESS_SECONDS = 6 * 3600

_LEASE_DUE = """
UPDATE content_queue q
   SET delivery_status = 'processing',
       leased_until    = now() + make_interval(secs => $2),
       leased_by       = $3,
       attempt_count   = q.attempt_count + 1
 WHERE q.id IN (
        SELECT c.id
          FROM content_queue c
         WHERE c.delivery_status = 'pending'
           AND c.scheduled_publish_time <= now()
           AND c.scheduled_publish_time > now() - make_interval(secs => $4)
           AND c.attempt_count < c.max_attempts
         ORDER BY c.scheduled_publish_time
         FOR UPDATE SKIP LOCKED
         LIMIT $1
 )
RETURNING q.id, q.tenant_id, q.profile_id, q.post_body_text,
          q.media_object_key, q.idempotency_key, q.scheduled_publish_time,
          q.attempt_count, q.max_attempts;
"""

_LOAD_CREDENTIAL = """
SELECT c.access_token_ct, c.access_token_nonce,
       c.refresh_token_ct, c.refresh_token_nonce,
       c.wrapped_dek, c.dek_nonce, c.kek_id, c.granted_scopes,
       c.token_expires_at, p.external_id, p.platform::text AS platform
  FROM api_credentials c
  JOIN social_profiles p ON p.id = c.profile_id
 WHERE c.profile_id = $1 AND c.tenant_id = $2;
"""

_REAP_STALE = """
UPDATE content_queue
   SET delivery_status = CASE
         WHEN attempt_count >= max_attempts THEN 'failed'::delivery_status
         ELSE 'pending'::delivery_status END,
       leased_until = NULL,
       leased_by    = NULL,
       last_error   = COALESCE(last_error, 'worker lease expired')
 WHERE delivery_status = 'processing'
   AND leased_until < now()
RETURNING id;
"""

# Posts that sat past the lateness horizon are surfaced rather than published.
_EXPIRE_STALE_PENDING = """
UPDATE content_queue
   SET delivery_status = 'failed',
       last_error = 'missed scheduled window'
 WHERE delivery_status = 'pending'
   AND scheduled_publish_time <= now() - make_interval(secs => $1)
RETURNING id;
"""


# How long the platform has to fetch the media URL we hand it.
MEDIA_URL_TTL_SECONDS = 3600


class Publisher:
    def __init__(
        self,
        db: Database,
        gateway: SocialMediaGateway,
        cipher: TokenCipher,
        store=None,
    ) -> None:
        self._db = db
        self._gateway = gateway
        self._cipher = cipher
        self._store = store
        self._worker_id = f"{socket.gethostname()}:{uuid.uuid4().hex[:8]}"

    async def _load_credential(
        self, profile_id: uuid.UUID, tenant_id: uuid.UUID
    ) -> PageCredential:
        row = await self._db.fetchrow(_LOAD_CREDENTIAL, profile_id, tenant_id)
        if row is None:
            raise GatewayError(f"no credential stored for profile {profile_id}")

        if row["token_expires_at"] and row["token_expires_at"] <= datetime.now(UTC):
            raise GatewayError("stored token has expired; profile needs re-auth")

        sealed = SealedToken(
            access_token_ct=bytes(row["access_token_ct"]),
            access_token_nonce=bytes(row["access_token_nonce"]),
            refresh_token_ct=bytes(row["refresh_token_ct"]) if row["refresh_token_ct"] else None,
            refresh_token_nonce=(
                bytes(row["refresh_token_nonce"]) if row["refresh_token_nonce"] else None
            ),
            wrapped_dek=bytes(row["wrapped_dek"]),
            dek_nonce=bytes(row["dek_nonce"]),
            kek_id=row["kek_id"],
        )
        access_token, _ = self._cipher.open(sealed)
        return PageCredential(
            page_id=row["external_id"],
            access_token=access_token,
            granted_scopes=frozenset(row["granted_scopes"] or ()),
        )

    async def _publish_one(self, item) -> None:
        item_id = item["id"]
        try:
            cred = await self._load_credential(item["profile_id"], item["tenant_id"])

            # The platform fetches media by URL, so an object key has to be
            # presigned first — the bucket is not public.
            media_url = None
            if item["media_object_key"]:
                if self._store is None:
                    raise GatewayError("post has media but no storage backend is configured")
                media_url = self._store.presign_get(
                    item["media_object_key"], MEDIA_URL_TTL_SECONDS
                )

            # Already past its slot, so publish immediately rather than asking
            # the platform to schedule something in the past.
            result = await self._gateway.publish_now(
                cred,
                item["post_body_text"],
                media_url=media_url,
                idempotency_key=str(item["idempotency_key"]),
            )

            await self._db.execute(
                """
                UPDATE content_queue
                   SET delivery_status = 'success',
                       external_post_id = $2,
                       published_at = now(),
                       leased_until = NULL,
                       leased_by = NULL,
                       last_error = NULL
                 WHERE id = $1
                """,
                item_id,
                result.post_id,
            )
            log.info("published queue item %s as %s", item_id, result.post_id)

        except (GatewayError, CryptoError) as exc:
            terminal = item["attempt_count"] >= item["max_attempts"]
            await self._db.execute(
                """
                UPDATE content_queue
                   SET delivery_status = CASE WHEN $3 THEN 'failed'::delivery_status
                                              ELSE 'pending'::delivery_status END,
                       leased_until = NULL,
                       leased_by = NULL,
                       last_error = $2
                 WHERE id = $1
                """,
                item_id,
                str(exc)[:2000],
                terminal,
            )
            log.warning(
                "queue item %s failed (attempt %d/%d): %s",
                item_id, item["attempt_count"], item["max_attempts"], exc,
            )

    async def tick(self) -> int:
        reaped = await self._db.fetch(_REAP_STALE)
        if reaped:
            log.info("reclaimed %d stale publish lease(s)", len(reaped))

        missed = await self._db.fetch(_EXPIRE_STALE_PENDING, float(MAX_LATENESS_SECONDS))
        if missed:
            log.warning("%d queued post(s) missed their window", len(missed))

        due = await self._db.fetch(
            _LEASE_DUE,
            BATCH_SIZE,
            float(LEASE_SECONDS),
            self._worker_id,
            float(MAX_LATENESS_SECONDS),
        )
        if not due:
            return 0

        await asyncio.gather(*(self._publish_one(item) for item in due))
        return len(due)

    async def run_forever(self) -> None:
        log.info("publisher worker %s started", self._worker_id)
        while True:
            try:
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
                await self.tick()
            except asyncio.CancelledError:
                log.info("publisher worker %s stopping", self._worker_id)
                raise
            except Exception:
                log.exception("publisher tick failed")
