"""Outbound social platform gateway.

Server-side only. Every call is an authenticated request to a platform's
official HTTP API using an OAuth token the page owner granted. This module
must never be invoked from a fleet device: posting from N handsets is
indistinguishable from N unrelated users and is what platform automation
policies exist to prevent. Publishing from the server under one attributable
app identity is the sanctioned path, and the one platforms can rate-limit
and revoke.

Meta Graph API mapping (v21.0):

  schedule_post       POST /{page-id}/feed
                      published=false, scheduled_publish_time=<unix>
                      scope: pages_manage_posts
                      window: 10 minutes to 30 days ahead (Meta-enforced)

  post_comment_reply  POST /{comment-id}/comments
                      scope: pages_manage_engagement

  list_comments       GET  /{post-id}/comments
                      scope: pages_read_engagement

All three require a Page access token (not a User token) and pass Meta App
Review before they work on pages outside your own dev role.
"""

from __future__ import annotations

import abc
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

log = logging.getLogger(__name__)

GRAPH_VERSION = "v21.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_VERSION}"

# Meta rejects scheduled_publish_time outside this window.
MIN_SCHEDULE_LEAD_SECONDS = 10 * 60
MAX_SCHEDULE_LEAD_SECONDS = 30 * 24 * 3600


class GatewayError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None, code: Any = None):
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(slots=True)
class ScheduledPost:
    post_id: str
    scheduled_for: datetime
    page_id: str


@dataclass(slots=True)
class CommentReply:
    reply_id: str
    in_reply_to: str
    page_id: str


@dataclass(slots=True)
class Comment:
    comment_id: str
    author_name: str
    message: str
    created_time: datetime


class SocialTransport(abc.ABC):
    """Pluggable backend so the gateway can be exercised without live calls."""

    @abc.abstractmethod
    async def post(self, path: str, data: dict[str, Any], token: str) -> dict[str, Any]: ...

    @abc.abstractmethod
    async def get(self, path: str, params: dict[str, Any], token: str) -> dict[str, Any]: ...


class MockTransport(SocialTransport):
    """Records calls and returns plausible Graph-shaped responses."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self._counter = 0

    def _next_id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}_{self._counter:06d}"

    async def post(self, path: str, data: dict[str, Any], token: str) -> dict[str, Any]:
        self.calls.append({"method": "POST", "path": path, "data": data})
        log.info("[mock] POST %s %s", path, {k: v for k, v in data.items() if k != "message"})
        if path.endswith("/feed"):
            return {"id": self._next_id("post")}
        if path.endswith("/photos"):
            # Meta's photos edge returns both ids; publish_now prefers post_id.
            return {"id": self._next_id("photo"), "post_id": self._next_id("post")}
        if path.endswith("/comments"):
            return {"id": self._next_id("reply")}
        return {"success": True}

    async def get(self, path: str, params: dict[str, Any], token: str) -> dict[str, Any]:
        self.calls.append({"method": "GET", "path": path, "params": params})
        log.info("[mock] GET %s", path)
        return {
            "data": [
                {
                    "id": "comment_000001",
                    "from": {"name": "Test User"},
                    "message": "Is this available in blue?",
                    "created_time": datetime.now(UTC).isoformat(),
                }
            ]
        }


class GraphTransport(SocialTransport):
    """Live Meta Graph API transport."""

    def __init__(self, http: httpx.AsyncClient, base_url: str = GRAPH_BASE) -> None:
        self._http = http
        self._base = base_url.rstrip("/")

    @staticmethod
    def _raise_for_graph_error(payload: dict[str, Any], status: int) -> None:
        err = payload.get("error")
        if err:
            raise GatewayError(
                err.get("message", "graph error"),
                status=status,
                code=err.get("code"),
            )

    async def post(self, path: str, data: dict[str, Any], token: str) -> dict[str, Any]:
        r = await self._http.post(
            f"{self._base}/{path.lstrip('/')}",
            data={**data, "access_token": token},
        )
        payload = r.json()
        self._raise_for_graph_error(payload, r.status_code)
        if r.status_code >= 400:
            raise GatewayError(f"graph POST {path} -> {r.status_code}", status=r.status_code)
        return payload

    async def get(self, path: str, params: dict[str, Any], token: str) -> dict[str, Any]:
        r = await self._http.get(
            f"{self._base}/{path.lstrip('/')}",
            params={**params, "access_token": token},
        )
        payload = r.json()
        self._raise_for_graph_error(payload, r.status_code)
        if r.status_code >= 400:
            raise GatewayError(f"graph GET {path} -> {r.status_code}", status=r.status_code)
        return payload


@dataclass(slots=True)
class PageCredential:
    page_id: str
    access_token: str
    granted_scopes: frozenset[str] = field(default_factory=frozenset)


class SocialMediaGateway:
    def __init__(self, transport: SocialTransport) -> None:
        self._transport = transport

    @staticmethod
    def _require_scope(cred: PageCredential, scope: str) -> None:
        # Empty scope set means the caller did not record them (mock/dev);
        # only enforce when the grant is actually known.
        if cred.granted_scopes and scope not in cred.granted_scopes:
            raise GatewayError(f"page {cred.page_id} lacks required scope {scope}")

    async def schedule_post(
        self, cred: PageCredential, content: str, timestamp: int
    ) -> ScheduledPost:
        """Schedule a post on a page you control.

        ``timestamp`` is unix seconds. Validated client-side against Meta's
        window so an out-of-range value fails here rather than after a
        round-trip.
        """
        self._require_scope(cred, "pages_manage_posts")

        if not content.strip():
            raise GatewayError("content must not be empty")

        lead = timestamp - int(time.time())
        if lead < MIN_SCHEDULE_LEAD_SECONDS:
            raise GatewayError(
                f"scheduled time must be at least {MIN_SCHEDULE_LEAD_SECONDS // 60} "
                "minutes in the future"
            )
        if lead > MAX_SCHEDULE_LEAD_SECONDS:
            raise GatewayError("scheduled time must be within 30 days")

        result = await self._transport.post(
            f"{cred.page_id}/feed",
            {
                "message": content,
                "published": "false",
                "scheduled_publish_time": str(timestamp),
            },
            cred.access_token,
        )
        log.info("scheduled post %s on page %s", result.get("id"), cred.page_id)
        return ScheduledPost(
            post_id=result["id"],
            scheduled_for=datetime.fromtimestamp(timestamp, UTC),
            page_id=cred.page_id,
        )

    async def post_comment_reply(
        self, cred: PageCredential, comment_id: str, text: str
    ) -> CommentReply:
        """Reply to a comment on your page as the page."""
        self._require_scope(cred, "pages_manage_engagement")

        if not text.strip():
            raise GatewayError("reply text must not be empty")
        if len(text) > 8000:
            raise GatewayError("reply text exceeds 8000 characters")

        result = await self._transport.post(
            f"{comment_id}/comments", {"message": text}, cred.access_token
        )
        log.info("replied %s to comment %s", result.get("id"), comment_id)
        return CommentReply(
            reply_id=result["id"], in_reply_to=comment_id, page_id=cred.page_id
        )

    async def publish_now(
        self,
        cred: PageCredential,
        content: str,
        *,
        media_url: str | None = None,
        idempotency_key: str | None = None,
    ) -> ScheduledPost:
        """Publish immediately.

        Used by the queue worker once a scheduled slot has arrived, since
        asking the platform to schedule a time in the past is rejected.

        ``idempotency_key`` is carried for tracing only. Graph has no
        idempotency header, so genuine double-publish protection comes from
        recording ``external_post_id`` and refusing to retry a row that
        already has one — not from anything sent on the wire.
        """
        self._require_scope(cred, "pages_manage_posts")
        if not content.strip():
            raise GatewayError("content must not be empty")

        data: dict[str, Any] = {"message": content, "published": "true"}
        if idempotency_key:
            data["client_reference"] = idempotency_key

        # Photos go to a different edge and return a post_id alongside the
        # photo id; text-only posts go to the feed edge. The url must be
        # publicly fetchable by Meta for the duration of the call.
        path = f"{cred.page_id}/photos" if media_url else f"{cred.page_id}/feed"
        if media_url:
            data["url"] = media_url

        result = await self._transport.post(path, data, cred.access_token)
        post_id = result.get("post_id") or result.get("id")
        if not post_id:
            raise GatewayError("platform accepted the post but returned no id")

        log.info("published %s on page %s", post_id, cred.page_id)
        return ScheduledPost(
            post_id=post_id, scheduled_for=datetime.now(UTC), page_id=cred.page_id
        )

    async def send_interaction_reply(
        self, cred: PageCredential, interaction_external_id: str, reply_text: str
    ) -> CommentReply:
        """Reply to a stored inbox interaction.

        Thin alias over :meth:`post_comment_reply` that names the inbox
        workflow. Callers pass the interaction's ``external_item_id``; mapping
        an internal interaction row to that id is the caller's job, so the
        gateway stays free of database concerns.
        """
        return await self.post_comment_reply(cred, interaction_external_id, reply_text)

    async def list_comments(
        self, cred: PageCredential, post_id: str, limit: int = 25
    ) -> list[Comment]:
        self._require_scope(cred, "pages_read_engagement")

        payload = await self._transport.get(
            f"{post_id}/comments",
            {"limit": min(limit, 100), "fields": "id,from,message,created_time"},
            cred.access_token,
        )
        out: list[Comment] = []
        for item in payload.get("data", []):
            raw = item.get("created_time")
            try:
                created = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except (AttributeError, ValueError):
                created = datetime.now(UTC)
            out.append(
                Comment(
                    comment_id=item["id"],
                    author_name=(item.get("from") or {}).get("name", "unknown"),
                    message=item.get("message", ""),
                    created_time=created,
                )
            )
        return out


def build_gateway(mock: bool, http: httpx.AsyncClient | None = None) -> SocialMediaGateway:
    if mock:
        return SocialMediaGateway(MockTransport())
    if http is None:
        raise ValueError("live gateway requires an httpx.AsyncClient")
    return SocialMediaGateway(GraphTransport(http))
