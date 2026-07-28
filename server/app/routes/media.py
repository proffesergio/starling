import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field

from ..config import Settings, get_settings
from ..errors import ProblemException
from ..security import Principal, current_operator
from ..storage import MAX_UPLOAD_BYTES, LocalObjectStore, StorageError, build_object_key

log = logging.getLogger(__name__)
router = APIRouter(prefix="/social/media", tags=["Media"])

MimeType = Literal["image/jpeg", "image/png", "image/webp", "video/mp4"]


class UploadUrlRequest(BaseModel):
    mime_type: MimeType
    declared_bytes: int = Field(ge=1, le=MAX_UPLOAD_BYTES)
    original_name: str | None = Field(default=None, max_length=255)


class UploadUrlResponse(BaseModel):
    asset_id: uuid.UUID
    object_key: str
    upload_url: str
    expires_in: int


class AssetResponse(BaseModel):
    asset_id: uuid.UUID
    object_key: str
    state: str
    mime_type: str
    actual_bytes: int | None


@router.post("/upload-url", response_model=UploadUrlResponse, status_code=201)
async def create_upload_url(
    request: Request,
    body: UploadUrlRequest,
    principal: Principal = Depends(current_operator),
    settings: Settings = Depends(get_settings),
) -> UploadUrlResponse:
    """Mint a presigned PUT so the console uploads directly to storage.

    Bytes never pass through this process, which is what keeps a 1 GB video
    from occupying an API worker for the length of the upload.
    """
    store = request.app.state.store
    try:
        key = build_object_key(principal.tenant_id, body.mime_type)
        url = store.presign_put(key, body.mime_type, settings.media_upload_ttl_seconds)
    except StorageError as exc:
        raise ProblemException(400, "Storage error", str(exc)) from exc

    expires_at = datetime.now(UTC) + timedelta(seconds=settings.media_upload_ttl_seconds)
    asset_id = await request.app.state.db.fetchval(
        """
        INSERT INTO media_assets
            (tenant_id, object_key, mime_type, declared_bytes, original_name,
             uploaded_by, upload_expires_at)
        VALUES ($1,$2,$3,$4,$5,$6,$7)
        RETURNING id
        """,
        principal.tenant_id, key, body.mime_type, body.declared_bytes,
        body.original_name, principal.subject_id, expires_at,
    )
    log.info("upload url issued for asset %s (%s)", asset_id, body.mime_type)
    return UploadUrlResponse(
        asset_id=asset_id,
        object_key=key,
        upload_url=url,
        expires_in=settings.media_upload_ttl_seconds,
    )


@router.post("/{asset_id}/complete", response_model=AssetResponse)
async def complete_upload(
    request: Request,
    asset_id: uuid.UUID,
    principal: Principal = Depends(current_operator),
) -> AssetResponse:
    """Confirm the object landed, and record its true size.

    The size is read back from storage rather than trusted from the client:
    ``declared_bytes`` is a claim made before the upload, and only the bucket
    knows what actually arrived.
    """
    db = request.app.state.db
    store = request.app.state.store

    row = await db.fetchrow(
        "SELECT object_key, state::text AS state, mime_type, declared_bytes "
        "FROM media_assets WHERE id = $1 AND tenant_id = $2",
        asset_id, principal.tenant_id,
    )
    if row is None:
        raise ProblemException(404, "Unknown asset", "No such media asset.")

    actual = await store.stat(row["object_key"])
    if actual is None:
        await db.execute(
            "UPDATE media_assets SET state = 'failed' WHERE id = $1", asset_id
        )
        raise ProblemException(
            409, "Upload not found", "No object exists at the issued key."
        )
    if actual > MAX_UPLOAD_BYTES:
        await db.execute(
            "UPDATE media_assets SET state = 'failed' WHERE id = $1", asset_id
        )
        raise ProblemException(413, "Object too large", f"{actual} bytes exceeds limit.")

    await db.execute(
        "UPDATE media_assets SET state = 'uploaded', actual_bytes = $2, "
        "uploaded_at = now() WHERE id = $1",
        asset_id, actual,
    )
    log.info("asset %s uploaded (%d bytes)", asset_id, actual)
    return AssetResponse(
        asset_id=asset_id, object_key=row["object_key"], state="uploaded",
        mime_type=row["mime_type"], actual_bytes=actual,
    )


# --- local backend only -----------------------------------------------------
# These two endpoints back LocalObjectStore's presigned URLs. With
# STORAGE_BACKEND=s3 they are never reached: the presigned URL points at the
# bucket instead. Authorisation is the HMAC in the query string, not a bearer
# token, because the browser PUTs directly.


def _local_store(request: Request) -> LocalObjectStore:
    store = request.app.state.store
    if not isinstance(store, LocalObjectStore):
        raise ProblemException(404, "Not found", "Not using the local storage backend.")
    return store


@router.put("/{object_key:path}")
async def local_put(
    request: Request,
    object_key: str,
    expires: int = Query(...),
    sig: str = Query(...),
) -> AssetResponse:
    store = _local_store(request)
    if not store.verify(object_key, "PUT", expires, sig):
        raise ProblemException(403, "Invalid signature", "Upload URL invalid or expired.")

    body = await request.body()
    if not body:
        raise ProblemException(400, "Empty body", "No bytes received.")
    if len(body) > MAX_UPLOAD_BYTES:
        raise ProblemException(413, "Object too large", "Exceeds the size limit.")

    written = await store.write(object_key, body)
    row = await request.app.state.db.fetchrow(
        "SELECT id, mime_type FROM media_assets WHERE object_key = $1", object_key
    )
    if row is None:
        raise ProblemException(404, "Unknown key", "No asset registered for this key.")

    return AssetResponse(
        asset_id=row["id"], object_key=object_key, state="pending",
        mime_type=row["mime_type"], actual_bytes=written,
    )


@router.get("/{object_key:path}")
async def local_get(
    request: Request,
    object_key: str,
    expires: int = Query(...),
    sig: str = Query(...),
) -> Response:
    store = _local_store(request)
    if not store.verify(object_key, "GET", expires, sig):
        raise ProblemException(403, "Invalid signature", "Download URL invalid or expired.")
    try:
        data = await store.read(object_key)
    except StorageError as exc:
        raise ProblemException(404, "Not found", str(exc)) from exc

    row = await request.app.state.db.fetchrow(
        "SELECT mime_type FROM media_assets WHERE object_key = $1", object_key
    )
    return Response(
        content=data, media_type=row["mime_type"] if row else "application/octet-stream"
    )
