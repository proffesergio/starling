"""Inbound platform webhooks.

Security model: Meta signs every POST body with HMAC-SHA256 keyed by the app
secret and sends it as ``X-Hub-Signature-256``. Anything failing that check is
recorded and dropped. Two rules matter and are easy to get wrong:

  * The signature covers the **raw bytes** Meta sent. Re-serialising the parsed
    JSON changes whitespace and key order and will never match, so the raw body
    is read before any parsing.
  * Comparison uses ``hmac.compare_digest``. A plain ``==`` on the hex digest
    leaks the correct prefix through timing and is forgeable given enough
    attempts.

Tenancy is derived from the page id in the payload, never from anything the
caller supplies. An unrecognised page is logged and ignored rather than
creating rows.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import PlainTextResponse

from ..config import Settings

log = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks", tags=["Webhooks"])

# Meta retries on non-2xx. Anything we have durably recorded must return 200,
# including duplicates and unknown pages, or the platform will hammer us.
_ACK = Response(status_code=200, content="EVENT_RECEIVED", media_type="text/plain")


def verify_meta_signature(raw_body: bytes, header: str | None, app_secret: str) -> bool:
    if not header or not app_secret:
        return False
    prefix, _, provided = header.partition("=")
    if prefix != "sha256" or not provided:
        return False
    expected = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, provided)


async def _record(
    db, *, platform: str, outcome: str, tenant_id=None, profile_id=None,
    page_id: str | None = None, seen: int = 0, stored: int = 0, detail: str | None = None,
) -> None:
    await db.execute(
        """
        INSERT INTO webhook_deliveries
            (platform, tenant_id, profile_id, external_page_id, outcome,
             entries_seen, entries_stored, detail)
        VALUES ($1::platform_type, $2, $3, $4, $5::webhook_outcome, $6, $7, $8)
        """,
        platform, tenant_id, profile_id, page_id, outcome, seen, stored,
        (detail or "")[:2000] or None,
    )


@router.get("/meta", response_class=PlainTextResponse)
async def verify_subscription(request: Request) -> Response:
    """Subscription handshake: echo hub.challenge when the verify token matches."""
    settings: Settings = request.app.state.settings
    params = request.query_params

    if params.get("hub.mode") != "subscribe":
        return PlainTextResponse("bad mode", status_code=400)

    token = params.get("hub.verify_token", "")
    if not settings.meta_verify_token or not hmac.compare_digest(
        token, settings.meta_verify_token
    ):
        log.warning("webhook subscription rejected: verify token mismatch")
        return PlainTextResponse("forbidden", status_code=403)

    challenge = params.get("hub.challenge", "")
    log.info("webhook subscription verified")
    return PlainTextResponse(challenge, status_code=200)


def _extract_comments(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """Pull comment-add events out of one page entry.

    Ignores edits and removals: this inbox is for items awaiting a reply, and
    a 'remove' verb refers to a comment that no longer exists to reply to.
    """
    out: list[dict[str, Any]] = []
    for change in entry.get("changes", []):
        if change.get("field") != "feed":
            continue
        value = change.get("value") or {}
        if value.get("item") != "comment" or value.get("verb") != "add":
            continue
        comment_id = value.get("comment_id")
        message = value.get("message")
        if not comment_id or not message:
            continue
        sender = value.get("from") or {}
        created = value.get("created_time")
        try:
            received = datetime.fromtimestamp(int(created), UTC) if created else datetime.now(UTC)
        except (TypeError, ValueError):
            received = datetime.now(UTC)
        out.append(
            {
                "external_item_id": comment_id,
                "author_name": sender.get("name") or "Unknown",
                "author_external_id": sender.get("id"),
                "message_content": message,
                "parent_external_id": value.get("post_id"),
                "received_at": received,
            }
        )
    return out


@router.post("/meta")
async def receive_meta(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    db = request.app.state.db

    raw = await request.body()
    if not verify_meta_signature(
        raw, request.headers.get("X-Hub-Signature-256"), settings.meta_app_secret
    ):
        await _record(db, platform="META_PAGE", outcome="bad_signature",
                      detail="signature verification failed")
        log.warning("rejected webhook with bad signature (%d bytes)", len(raw))
        # 403, not 200: this is the one case we do not want Meta to stop
        # retrying for, and a silent 200 would hide a misconfigured secret.
        return Response(status_code=403, content="invalid signature")

    try:
        payload = await request.json()
    except Exception:
        await _record(db, platform="META_PAGE", outcome="malformed", detail="body is not JSON")
        return _ACK

    if payload.get("object") != "page":
        await _record(db, platform="META_PAGE", outcome="ignored",
                      detail=f"object={payload.get('object')!r}")
        return _ACK

    for entry in payload.get("entry", []):
        page_id = str(entry.get("id", ""))
        if not page_id:
            await _record(db, platform="META_PAGE", outcome="malformed", detail="entry has no id")
            continue

        profile = await db.fetchrow(
            """
            SELECT id, tenant_id FROM social_profiles
             WHERE platform = 'META_PAGE' AND external_id = $1
               AND status NOT IN ('disabled', 'revoked')
            """,
            page_id,
        )
        if profile is None:
            await _record(db, platform="META_PAGE", outcome="unknown_profile", page_id=page_id)
            log.info("webhook for unknown page %s ignored", page_id)
            continue

        comments = _extract_comments(entry)
        if not comments:
            await _record(db, platform="META_PAGE", outcome="ignored",
                          tenant_id=profile["tenant_id"], profile_id=profile["id"],
                          page_id=page_id, detail="no actionable comment events")
            continue

        # Meta redelivers on any non-2xx, so ingestion must be idempotent.
        # ON CONFLICT targets the (profile_id, external_item_id) unique index.
        stored = await db.fetch(
            """
            INSERT INTO incoming_interactions
                (tenant_id, profile_id, external_item_id, kind, author_name,
                 author_external_id, message_content, parent_external_id, received_at)
            SELECT $1, $2, x.external_item_id, 'comment', x.author_name,
                   x.author_external_id, x.message_content, x.parent_external_id,
                   x.received_at
              FROM unnest($3::text[], $4::text[], $5::text[], $6::text[],
                          $7::text[], $8::timestamptz[])
                AS x(external_item_id, author_name, author_external_id,
                     message_content, parent_external_id, received_at)
            ON CONFLICT (profile_id, external_item_id) DO NOTHING
            RETURNING id
            """,
            profile["tenant_id"], profile["id"],
            [c["external_item_id"] for c in comments],
            [c["author_name"] for c in comments],
            [c["author_external_id"] for c in comments],
            [c["message_content"] for c in comments],
            [c["parent_external_id"] for c in comments],
            [c["received_at"] for c in comments],
        )

        await _record(
            db, platform="META_PAGE",
            outcome="accepted" if stored else "duplicate",
            tenant_id=profile["tenant_id"], profile_id=profile["id"],
            page_id=page_id, seen=len(comments), stored=len(stored),
        )
        log.info(
            "webhook page %s: %d event(s), %d stored", page_id, len(comments), len(stored)
        )

    return _ACK
