import logging
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from ..crypto import CryptoError, SealedToken
from ..errors import ProblemException
from ..gateway import GatewayError, PageCredential
from ..security import Principal, current_operator

log = logging.getLogger(__name__)
router = APIRouter(prefix="/social", tags=["Social"])


class SocialProfile(BaseModel):
    profile_id: uuid.UUID
    profile_name: str
    platform: str
    external_id: str
    status: str
    timezone: str
    avatar_url: str | None
    token_expires_at: datetime | None
    days_until_expiry: int | None
    granted_scopes: list[str]
    queued_posts: int
    unreplied: int


class Interaction(BaseModel):
    interaction_id: uuid.UUID
    profile_id: uuid.UUID
    profile_name: str
    platform: str
    external_item_id: str
    kind: str
    author_name: str
    message_content: str
    received_at: datetime
    replied_at: datetime | None
    reply_text: str | None


class SchedulePostRequest(BaseModel):
    profile_id: uuid.UUID
    post_body_text: str = Field(min_length=1, max_length=63206)
    # ISO 8601; must be at least a few minutes ahead.
    scheduled_publish_time: datetime
    media_asset_id: uuid.UUID | None = None


class QueuedPost(BaseModel):
    post_id: uuid.UUID
    profile_id: uuid.UUID
    profile_name: str
    post_body_text: str
    scheduled_publish_time: datetime
    delivery_status: str
    external_post_id: str | None
    attempt_count: int
    last_error: str | None
    has_media: bool


class ReplyRequest(BaseModel):
    reply_text: str = Field(min_length=1, max_length=8000)


class ReplyResponse(BaseModel):
    interaction_id: uuid.UUID
    reply_external_id: str
    replied_at: datetime


@router.get("/profiles", response_model=list[SocialProfile])
async def list_profiles(
    request: Request, principal: Principal = Depends(current_operator)
) -> list[SocialProfile]:
    db = request.app.state.db
    rows = await db.fetch(
        """
        SELECT p.id, p.profile_name, p.platform::text AS platform, p.external_id,
               p.status::text AS status, p.timezone, p.avatar_url,
               c.token_expires_at, COALESCE(c.granted_scopes, '{}') AS granted_scopes,
               (SELECT count(*) FROM content_queue q
                 WHERE q.profile_id = p.id AND q.delivery_status = 'pending') AS queued_posts,
               (SELECT count(*) FROM incoming_interactions i
                 WHERE i.profile_id = p.id AND i.replied_at IS NULL
                   AND NOT i.is_hidden) AS unreplied
          FROM social_profiles p
          LEFT JOIN api_credentials c ON c.profile_id = p.id
         WHERE p.tenant_id = $1
         ORDER BY p.profile_name
        """,
        principal.tenant_id,
    )

    now = datetime.now(UTC)
    out: list[SocialProfile] = []
    for r in rows:
        expires = r["token_expires_at"]
        out.append(
            SocialProfile(
                profile_id=r["id"],
                profile_name=r["profile_name"],
                platform=r["platform"],
                external_id=r["external_id"],
                status=r["status"],
                timezone=r["timezone"],
                avatar_url=r["avatar_url"],
                token_expires_at=expires,
                days_until_expiry=(expires - now).days if expires else None,
                granted_scopes=list(r["granted_scopes"]),
                queued_posts=r["queued_posts"],
                unreplied=r["unreplied"],
            )
        )
    return out


@router.post("/posts", response_model=QueuedPost, status_code=201)
async def schedule_post(
    request: Request,
    body: SchedulePostRequest,
    principal: Principal = Depends(current_operator),
) -> QueuedPost:
    from datetime import UTC, timedelta

    if body.scheduled_publish_time <= datetime.now(UTC) + timedelta(minutes=1):
        raise ProblemException(
            400, "Schedule too soon", "Scheduled time must be at least a minute ahead."
        )

    db = request.app.state.db
    # The profile-publishable and media-usable triggers do the real gating;
    # translate their check violations into 4xx rather than leaking a 500.
    try:
        row = await db.fetchrow(
            """
            INSERT INTO content_queue
                (tenant_id, profile_id, post_body_text, scheduled_publish_time,
                 media_asset_id, created_by)
            VALUES ($1, $2, $3, $4, $5, $6)
            RETURNING id
            """,
            principal.tenant_id, body.profile_id, body.post_body_text,
            body.scheduled_publish_time, body.media_asset_id, principal.subject_id,
        )
    except Exception as exc:
        msg = str(exc)
        if "not authorised" in msg or "cannot accept" in msg or "another tenant" in msg \
                or "not found" in msg or "not uploaded" in msg:
            raise ProblemException(409, "Cannot schedule", msg.splitlines()[0]) from exc
        raise
    return await _one_post(db, row["id"], principal.tenant_id)


@router.get("/posts", response_model=list[QueuedPost])
async def list_posts(
    request: Request,
    principal: Principal = Depends(current_operator),
    profile_id: uuid.UUID | None = None,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[QueuedPost]:
    db = request.app.state.db
    rows = await db.fetch(
        """
        SELECT q.id, q.profile_id, p.profile_name, q.post_body_text,
               q.scheduled_publish_time, q.delivery_status::text AS delivery_status,
               q.external_post_id, q.attempt_count, q.last_error,
               (q.media_object_key IS NOT NULL) AS has_media
          FROM content_queue q
          JOIN social_profiles p ON p.id = q.profile_id
         WHERE q.tenant_id = $1
           AND ($2::uuid IS NULL OR q.profile_id = $2)
         ORDER BY q.scheduled_publish_time DESC
         LIMIT $3
        """,
        principal.tenant_id, profile_id, limit,
    )
    return [_row_to_post(r) for r in rows]


@router.post("/posts/{post_id}/cancel", response_model=QueuedPost)
async def cancel_post(
    request: Request,
    post_id: uuid.UUID,
    principal: Principal = Depends(current_operator),
) -> QueuedPost:
    db = request.app.state.db
    # Only a still-pending post can be cancelled; one already processing or
    # sent must not be touched.
    updated = await db.execute(
        """
        UPDATE content_queue SET delivery_status = 'cancelled'
         WHERE id = $1 AND tenant_id = $2 AND delivery_status = 'pending'
        """,
        post_id, principal.tenant_id,
    )
    if updated.endswith(" 0"):
        raise ProblemException(
            409, "Cannot cancel", "Post is not pending, or does not exist."
        )
    return await _one_post(db, post_id, principal.tenant_id)


def _row_to_post(r) -> "QueuedPost":
    return QueuedPost(
        post_id=r["id"], profile_id=r["profile_id"], profile_name=r["profile_name"],
        post_body_text=r["post_body_text"],
        scheduled_publish_time=r["scheduled_publish_time"],
        delivery_status=r["delivery_status"], external_post_id=r["external_post_id"],
        attempt_count=r["attempt_count"], last_error=r["last_error"],
        has_media=r["has_media"],
    )


async def _one_post(db, post_id: uuid.UUID, tenant_id: uuid.UUID) -> "QueuedPost":
    r = await db.fetchrow(
        """
        SELECT q.id, q.profile_id, p.profile_name, q.post_body_text,
               q.scheduled_publish_time, q.delivery_status::text AS delivery_status,
               q.external_post_id, q.attempt_count, q.last_error,
               (q.media_object_key IS NOT NULL) AS has_media
          FROM content_queue q JOIN social_profiles p ON p.id = q.profile_id
         WHERE q.id = $1 AND q.tenant_id = $2
        """,
        post_id, tenant_id,
    )
    return _row_to_post(r)


@router.get("/inbox", response_model=list[Interaction])
async def inbox(
    request: Request,
    principal: Principal = Depends(current_operator),
    profile_id: uuid.UUID | None = None,
    unreplied_only: bool = True,
    limit: int = Query(default=100, ge=1, le=500),
) -> list[Interaction]:
    db = request.app.state.db
    rows = await db.fetch(
        """
        SELECT i.id, i.profile_id, p.profile_name, p.platform::text AS platform,
               i.external_item_id, i.kind::text AS kind, i.author_name,
               i.message_content, i.received_at, i.replied_at, i.reply_text
          FROM incoming_interactions i
          JOIN social_profiles p ON p.id = i.profile_id
         WHERE i.tenant_id = $1
           AND NOT i.is_hidden
           AND ($2::uuid IS NULL OR i.profile_id = $2)
           AND (NOT $3 OR i.replied_at IS NULL)
         ORDER BY i.received_at DESC
         LIMIT $4
        """,
        principal.tenant_id, profile_id, unreplied_only, limit,
    )
    return [
        Interaction(
            interaction_id=r["id"], profile_id=r["profile_id"],
            profile_name=r["profile_name"], platform=r["platform"],
            external_item_id=r["external_item_id"], kind=r["kind"],
            author_name=r["author_name"], message_content=r["message_content"],
            received_at=r["received_at"], replied_at=r["replied_at"],
            reply_text=r["reply_text"],
        )
        for r in rows
    ]


@router.post("/inbox/{interaction_id}/reply", response_model=ReplyResponse)
async def reply_to_interaction(
    request: Request,
    interaction_id: uuid.UUID,
    body: ReplyRequest,
    principal: Principal = Depends(current_operator),
) -> ReplyResponse:
    gateway = request.app.state.gateway
    cipher = request.app.state.cipher
    if gateway is None or cipher is None:
        raise ProblemException(
            503, "Social gateway unavailable", "TOKEN_KEK is not configured."
        )

    db = request.app.state.db
    row = await db.fetchrow(
        """
        SELECT i.external_item_id, i.replied_at, p.external_id AS page_id,
               c.access_token_ct, c.access_token_nonce,
               c.refresh_token_ct, c.refresh_token_nonce,
               c.wrapped_dek, c.dek_nonce, c.kek_id,
               COALESCE(c.granted_scopes,'{}') AS granted_scopes
          FROM incoming_interactions i
          JOIN social_profiles p ON p.id = i.profile_id
          LEFT JOIN api_credentials c ON c.profile_id = p.id
         WHERE i.id = $1 AND i.tenant_id = $2
        """,
        interaction_id,
        principal.tenant_id,
    )
    if row is None:
        raise ProblemException(404, "Unknown interaction", "No such interaction.")
    if row["replied_at"] is not None:
        raise ProblemException(
            409, "Already replied", "This interaction already has a reply."
        )
    if row["access_token_ct"] is None:
        raise ProblemException(
            409, "No credential", "The profile has no stored credential."
        )

    try:
        access_token, _ = cipher.open(
            SealedToken(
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
        )
    except CryptoError as exc:
        log.exception("credential decryption failed for interaction %s", interaction_id)
        raise ProblemException(500, "Credential unreadable", str(exc)) from exc

    cred = PageCredential(
        page_id=row["page_id"],
        access_token=access_token,
        granted_scopes=frozenset(row["granted_scopes"]),
    )

    try:
        result = await gateway.send_interaction_reply(
            cred, row["external_item_id"], body.reply_text
        )
    except GatewayError as exc:
        raise ProblemException(502, "Platform rejected the reply", str(exc)) from exc

    # Conditional on replied_at so two operators racing the same item cannot
    # both post; the loser gets 409 rather than a duplicate public reply.
    updated = await db.execute(
        """
        UPDATE incoming_interactions
           SET replied_at = now(), replied_by = $2,
               reply_external_id = $3, reply_text = $4
         WHERE id = $1 AND replied_at IS NULL
        """,
        interaction_id, principal.subject_id, result.reply_id, body.reply_text,
    )
    if updated.endswith(" 0"):
        raise ProblemException(409, "Already replied", "Another operator replied first.")

    log.info("interaction %s replied as %s", interaction_id, result.reply_id)
    return ReplyResponse(
        interaction_id=interaction_id,
        reply_external_id=result.reply_id,
        replied_at=datetime.now(UTC),
    )
