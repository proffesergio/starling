"""Housekeeping worker.

Two sweeps that keep tables from accumulating dead rows:

  * Media assets whose presigned upload window closed while still ``pending``
    are abandoned uploads. Mark them ``expired`` and delete any object that
    did land, so storage does not fill with orphans.
  * OAuth state nonces past their TTL are dead weight; delete them.

The scheduled-post lateness sweep lives in the publisher, which already holds
the lease logic; duplicating it here would risk two workers disagreeing.
"""

from __future__ import annotations

import asyncio
import logging

from ..db import Database

log = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 900

_EXPIRE_PENDING_MEDIA = """
UPDATE media_assets
   SET state = 'expired'
 WHERE state = 'pending'
   AND upload_expires_at < now()
RETURNING id, object_key;
"""

_DELETE_STALE_OAUTH = """
DELETE FROM oauth_states
 WHERE consumed_at IS NOT NULL
    OR expires_at < now() - interval '1 hour'
RETURNING id;
"""


class Janitor:
    def __init__(self, db: Database, store=None) -> None:
        self._db = db
        self._store = store

    async def tick(self) -> tuple[int, int]:
        expired = await self._db.fetch(_EXPIRE_PENDING_MEDIA)
        for row in expired:
            # Best-effort: the row is already marked expired, so a failed
            # object delete is a storage-cost leak, not a correctness bug.
            if self._store is not None and hasattr(self._store, "delete"):
                try:
                    await self._store.delete(row["object_key"])
                except Exception:  # noqa: BLE001 - object may never have landed
                    log.debug("could not delete orphan object %s", row["object_key"])
        if expired:
            log.info("expired %d abandoned upload(s)", len(expired))

        purged = await self._db.fetch(_DELETE_STALE_OAUTH)
        if purged:
            log.info("purged %d stale oauth state(s)", len(purged))

        return len(expired), len(purged)

    async def run_forever(self) -> None:
        log.info("janitor started")
        while True:
            try:
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
                await self.tick()
            except asyncio.CancelledError:
                log.info("janitor stopping")
                raise
            except Exception:
                log.exception("janitor tick failed")
