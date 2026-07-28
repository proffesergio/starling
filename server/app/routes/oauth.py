"""Meta OAuth connect flow.

Three legs:

  1. ``POST /oauth/meta/start`` — operator-authenticated. Mints a single-use
     ``state`` nonce, stores only its SHA-256, and returns the Facebook
     authorisation URL.
  2. Operator consents in the browser (or in the native Android app via the
     Facebook Login SDK, which produces the same authorisation code).
  3. ``GET /oauth/meta/callback`` — hit by Facebook's redirect. Unauthenticated
     by necessity, so ``state`` is the only thing binding the callback to the
     tenant that started it. Without that check an attacker could attach their
     own page to someone else's tenant.

The short-lived user token is exchanged for a long-lived one, then traded for
per-page tokens. Only page tokens are persisted, encrypted; the user token is
discarded once pages are enumerated.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from ..config import Settings, get_settings
from ..errors import ProblemException
from ..security import Principal, current_operator

log = logging.getLogger(__name__)
router = APIRouter(prefix="/oauth", tags=["OAuth"])

# pages_show_list is required to enumerate pages; the rest are what the
# scheduler and inbox actually call.
META_SCOPES = [
    "pages_show_list",
    "pages_manage_posts",
    "pages_manage_engagement",
    "pages_read_engagement",
]


class StartResponse(BaseModel):
    authorize_url: str
    expires_in: int


class ExchangeRequest(BaseModel):
    code: str = Field(min_length=8, max_length=1024)
    # Must match the redirect the SDK used, or Meta rejects the exchange.
    redirect_uri: str | None = None


class AttachedProfile(BaseModel):
    profile_id: uuid.UUID
    profile_name: str
    external_id: str
    granted_scopes: list[str]


class ExchangeResponse(BaseModel):
    attached: int
    profiles: list[AttachedProfile]


class ExchangeFailed(Exception):
    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def _hash_state(state: str) -> bytes:
    return hashlib.sha256(state.encode()).digest()


async def _exchange_and_store(
    request: Request,
    settings: Settings,
    *,
    tenant_id: uuid.UUID,
    initiated_by: uuid.UUID | None,
    code: str,
    redirect_uri: str,
) -> list[AttachedProfile]:
    """Trade an auth code for page tokens and store them sealed.

    Shared by the browser callback and the native-SSO exchange so the two
    entry points cannot drift apart. Raises :class:`ExchangeFailed` with a
    caller-safe message; each route decides whether that becomes a redirect
    or a problem response.
    """
    db = request.app.state.db
    cipher = request.app.state.cipher
    http = request.app.state.http

    if cipher is None:
        raise ExchangeFailed("token encryption unavailable")

    base = f"https://graph.facebook.com/{settings.meta_graph_version}"

    try:
        r = await http.get(
            f"{base}/oauth/access_token",
            params={
                "client_id": settings.meta_app_id,
                "client_secret": settings.meta_app_secret,
                "redirect_uri": redirect_uri,
                "code": code,
            },
        )
        data = r.json()
        if "error" in data:
            raise ExchangeFailed(data["error"].get("message", "code exchange failed"))
        short_token = data["access_token"]

        r = await http.get(
            f"{base}/oauth/access_token",
            params={
                "grant_type": "fb_exchange_token",
                "client_id": settings.meta_app_id,
                "client_secret": settings.meta_app_secret,
                "fb_exchange_token": short_token,
            },
        )
        data = r.json()
        if "error" in data:
            raise ExchangeFailed(data["error"].get("message", "token exchange failed"))
        long_token = data["access_token"]
        expires_at = datetime.now(UTC) + timedelta(
            seconds=int(data.get("expires_in") or 60 * 24 * 3600)
        )

        r = await http.get(
            f"{base}/me/accounts",
            params={"fields": "id,name,access_token,tasks", "access_token": long_token},
        )
        data = r.json()
        if "error" in data:
            raise ExchangeFailed(data["error"].get("message", "page listing failed"))
        pages = data.get("data", [])
    except ExchangeFailed:
        raise
    except Exception as exc:
        log.exception("oauth exchange failed")
        raise ExchangeFailed("platform exchange failed") from exc

    attached: list[AttachedProfile] = []
    for page in pages:
        page_id, page_name = page.get("id"), page.get("name")
        page_token = page.get("access_token")
        if not (page_id and page_token):
            continue

        # 'tasks' reflects what this user may actually do on the page; storing
        # it lets the gateway's scope check fail fast rather than at publish.
        tasks = page.get("tasks") or []
        scopes = [s for s in META_SCOPES if s != "pages_show_list"]
        if "CREATE_CONTENT" not in tasks:
            scopes = [s for s in scopes if s != "pages_manage_posts"]
        if "MODERATE" not in tasks:
            scopes = [s for s in scopes if s != "pages_manage_engagement"]

        sealed = cipher.seal(page_token)
        async with db.transaction() as conn:
            profile_id = await conn.fetchval(
                """
                INSERT INTO social_profiles
                    (tenant_id, profile_name, platform, external_id, connected_by)
                VALUES ($1, $2, 'META_PAGE', $3, $4)
                ON CONFLICT (tenant_id, platform, external_id)
                DO UPDATE SET profile_name = EXCLUDED.profile_name,
                              last_synced_at = now()
                RETURNING id
                """,
                tenant_id, page_name or f"Page {page_id}", page_id, initiated_by,
            )
            await conn.execute(
                """
                INSERT INTO api_credentials
                    (profile_id, tenant_id, access_token_ct, access_token_nonce,
                     wrapped_dek, dek_nonce, kek_id, granted_scopes, token_expires_at)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
                ON CONFLICT (profile_id) DO UPDATE SET
                    access_token_ct    = EXCLUDED.access_token_ct,
                    access_token_nonce = EXCLUDED.access_token_nonce,
                    wrapped_dek        = EXCLUDED.wrapped_dek,
                    dek_nonce          = EXCLUDED.dek_nonce,
                    kek_id             = EXCLUDED.kek_id,
                    granted_scopes     = EXCLUDED.granted_scopes,
                    token_expires_at   = EXCLUDED.token_expires_at,
                    refresh_failure_count = 0,
                    last_refreshed_at  = now()
                """,
                profile_id, tenant_id, sealed.access_token_ct, sealed.access_token_nonce,
                sealed.wrapped_dek, sealed.dek_nonce, sealed.kek_id, scopes, expires_at,
            )
        attached.append(
            AttachedProfile(
                profile_id=profile_id,
                profile_name=page_name or f"Page {page_id}",
                external_id=page_id,
                granted_scopes=scopes,
            )
        )

    log.info("attached %d page(s) to tenant %s", len(attached), tenant_id)
    return attached


@router.post("/meta/start", response_model=StartResponse)
async def start_meta_connect(
    request: Request,
    principal: Principal = Depends(current_operator),
    settings: Settings = Depends(get_settings),
) -> StartResponse:
    if not settings.meta_app_id or not settings.meta_app_secret:
        raise ProblemException(
            503, "Meta app not configured", "META_APP_ID and META_APP_SECRET are unset."
        )

    state = secrets.token_urlsafe(32)
    expires_at = datetime.now(UTC) + timedelta(seconds=settings.oauth_state_ttl_seconds)

    await request.app.state.db.execute(
        """
        INSERT INTO oauth_states
            (tenant_id, initiated_by, state_hash, platform, redirect_uri,
             requested_scopes, expires_at)
        VALUES ($1, $2, $3, 'META_PAGE', $4, $5, $6)
        """,
        principal.tenant_id, principal.subject_id, _hash_state(state),
        settings.oauth_redirect_uri, META_SCOPES, expires_at,
    )

    query = urlencode(
        {
            "client_id": settings.meta_app_id,
            "redirect_uri": settings.oauth_redirect_uri,
            "state": state,
            "scope": ",".join(META_SCOPES),
            "response_type": "code",
        }
    )
    url = f"https://www.facebook.com/{settings.meta_graph_version}/dialog/oauth?{query}"
    log.info("oauth start for tenant %s", principal.tenant_id)
    return StartResponse(authorize_url=url, expires_in=settings.oauth_state_ttl_seconds)


@router.get("/meta/callback")
async def meta_callback(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> RedirectResponse:
    db = request.app.state.db
    params = request.query_params

    def back(status: str, detail: str = "") -> RedirectResponse:
        q = urlencode({"connect": status, **({"detail": detail} if detail else {})})
        return RedirectResponse(f"{settings.console_url}/?{q}", status_code=303)

    if params.get("error"):
        log.info("oauth denied: %s", params.get("error_description"))
        return back("denied", params.get("error_description", "")[:200])

    code, state = params.get("code"), params.get("state")
    if not code or not state:
        return back("error", "missing code or state")

    # Single-use: claim the state row atomically so a replayed callback cannot
    # attach a second time.
    row = await db.fetchrow(
        """
        UPDATE oauth_states
           SET consumed_at = now()
         WHERE state_hash = $1 AND consumed_at IS NULL AND expires_at > now()
         RETURNING tenant_id, initiated_by, redirect_uri
        """,
        _hash_state(state),
    )
    if row is None:
        log.warning("oauth callback with unknown, expired, or reused state")
        return back("error", "invalid or expired state")

    try:
        attached = await _exchange_and_store(
            request,
            settings,
            tenant_id=row["tenant_id"],
            initiated_by=row["initiated_by"],
            code=code,
            redirect_uri=row["redirect_uri"],
        )
    except ExchangeFailed as exc:
        return back("error", exc.detail[:200])

    if not attached:
        return back("empty", "no pages available for this account")
    return back("ok", f"{len(attached)} page(s) connected")


@router.post("/meta/exchange", response_model=ExchangeResponse)
async def exchange_native_code(
    request: Request,
    body: ExchangeRequest,
    principal: Principal = Depends(current_operator),
    settings: Settings = Depends(get_settings),
) -> ExchangeResponse:
    """Attach pages from an auth code produced by the Android Login SDK.

    No ``state`` leg: the SDK returns the code directly rather than through a
    redirect, and the operator's own bearer token already binds the request to
    a tenant — which is exactly what ``state`` protects in the browser flow.

    The device sends only the short-lived, single-use code. ``META_APP_SECRET``
    stays server-side and must never ship inside an APK.
    """
    if not settings.meta_app_id or not settings.meta_app_secret:
        raise ProblemException(
            503, "Meta app not configured", "META_APP_ID and META_APP_SECRET are unset."
        )

    try:
        attached = await _exchange_and_store(
            request,
            settings,
            tenant_id=principal.tenant_id,
            initiated_by=principal.subject_id,
            code=body.code,
            redirect_uri=body.redirect_uri or settings.oauth_redirect_uri,
        )
    except ExchangeFailed as exc:
        raise ProblemException(502, "Platform rejected the exchange", exc.detail) from exc

    if not attached:
        raise ProblemException(
            409, "No pages available", "This account administers no eligible pages."
        )

    return ExchangeResponse(attached=len(attached), profiles=attached)
