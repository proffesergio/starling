"""Token refresh worker.

Meta long-lived page tokens last roughly 60 days. Without this worker a
connected page silently stops working two months after it was attached, and
the first symptom is a failed publish.

Refresh runs well before expiry so there is room to retry. Three consecutive
failures drive ``refresh_failure_count`` to 3, which the
``sync_profile_token_status`` trigger turns into ``needs_reauth`` — the state
the console surfaces as "Reconnect required".
"""

from __future__ import annotations

import asyncio
import logging

from ..crypto import CryptoError, SealedToken, TokenCipher
from ..db import Database

log = logging.getLogger(__name__)

# Long-lived tokens run ~60 days; starting at 14 days out leaves plenty of
# retries before anything actually breaks.
REFRESH_WINDOW_DAYS = 14
POLL_INTERVAL_SECONDS = 3600
BATCH_SIZE = 25

_DUE = """
SELECT c.profile_id, c.tenant_id, c.kek_id, c.refresh_failure_count,
       c.access_token_ct, c.access_token_nonce,
       c.refresh_token_ct, c.refresh_token_nonce,
       c.wrapped_dek, c.dek_nonce,
       p.external_id, p.profile_name
  FROM api_credentials c
  JOIN social_profiles p ON p.id = c.profile_id
 WHERE p.platform = 'META_PAGE'
   AND p.status NOT IN ('revoked', 'disabled')
   AND c.token_expires_at IS NOT NULL
   AND c.token_expires_at <= now() + make_interval(days => $1)
   -- Back off once a credential is already failing; re-auth is a human task.
   AND c.refresh_failure_count < 3
 ORDER BY c.token_expires_at
 LIMIT $2;
"""

_RECORD_SUCCESS = """
UPDATE api_credentials
   SET access_token_ct    = $2,
       access_token_nonce = $3,
       wrapped_dek        = $4,
       dek_nonce          = $5,
       kek_id             = $6,
       token_expires_at   = now() + make_interval(secs => $7),
       last_refreshed_at  = now(),
       refresh_failure_count = 0
 WHERE profile_id = $1;
"""

# Bumping the counter is what eventually flips the profile to needs_reauth,
# via the trigger on this column.
_RECORD_FAILURE = """
UPDATE api_credentials
   SET refresh_failure_count = refresh_failure_count + 1
 WHERE profile_id = $1
RETURNING refresh_failure_count;
"""


class TokenRefresher:
    def __init__(self, db: Database, cipher: TokenCipher, http, settings) -> None:
        self._db = db
        self._cipher = cipher
        self._http = http
        self._settings = settings

    def _seal_from_row(self, row) -> SealedToken:
        return SealedToken(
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

    async def _refresh_one(self, row) -> bool:
        profile_id = row["profile_id"]
        s = self._settings
        base = f"https://graph.facebook.com/{s.meta_graph_version}"

        try:
            current_token, _ = self._cipher.open(self._seal_from_row(row))
        except CryptoError:
            # Undecryptable means the KEK that sealed it is gone. Retrying
            # cannot help, so fail it straight through to needs_reauth.
            log.exception("cannot decrypt credential for profile %s", profile_id)
            await self._db.execute(
                "UPDATE api_credentials SET refresh_failure_count = 3 WHERE profile_id = $1",
                profile_id,
            )
            return False

        try:
            r = await self._http.get(
                f"{base}/oauth/access_token",
                params={
                    "grant_type": "fb_exchange_token",
                    "client_id": s.meta_app_id,
                    "client_secret": s.meta_app_secret,
                    "fb_exchange_token": current_token,
                },
            )
            data = r.json()
            if "error" in data:
                raise RuntimeError(data["error"].get("message", "refresh rejected"))
            new_token = data["access_token"]
            expires_in = int(data.get("expires_in") or 60 * 24 * 3600)
        except Exception as exc:  # noqa: BLE001 - any failure is a refresh failure
            count = await self._db.fetchval(_RECORD_FAILURE, profile_id)
            log.warning(
                "refresh failed for %s (%s), failure %d/3: %s",
                row["profile_name"], profile_id, count, exc,
            )
            return False

        sealed = self._cipher.seal(new_token)
        await self._db.execute(
            _RECORD_SUCCESS,
            profile_id, sealed.access_token_ct, sealed.access_token_nonce,
            sealed.wrapped_dek, sealed.dek_nonce, sealed.kek_id, float(expires_in),
        )
        log.info(
            "refreshed %s (%s), valid another %d days",
            row["profile_name"], profile_id, expires_in // 86400,
        )
        return True

    async def tick(self) -> tuple[int, int]:
        rows = await self._db.fetch(_DUE, REFRESH_WINDOW_DAYS, BATCH_SIZE)
        if not rows:
            return 0, 0

        # Sequential rather than gathered: refreshes are rare, and serialising
        # keeps well clear of Meta's per-app rate limit.
        succeeded = 0
        for row in rows:
            if await self._refresh_one(row):
                succeeded += 1
        log.info("token refresh: %d/%d succeeded", succeeded, len(rows))
        return succeeded, len(rows) - succeeded

    async def run_forever(self) -> None:
        log.info("token refresher started (window=%d days)", REFRESH_WINDOW_DAYS)
        while True:
            try:
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
                await self.tick()
            except asyncio.CancelledError:
                log.info("token refresher stopping")
                raise
            except Exception:
                log.exception("token refresh tick failed")
