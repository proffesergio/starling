"""Object storage for post media.

The console uploads bytes straight to the bucket with a presigned PUT, so
media never transits the API process. Two backends:

  * :class:`S3ObjectStore` — S3, R2, or any S3-compatible endpoint.
  * :class:`LocalObjectStore` — filesystem plus HMAC-signed URLs served by
    this app, so the whole flow is testable without cloud credentials.

Both presign locally: signing is pure computation, no network round trip, so
these calls are safe to make from async code without a thread.
"""

from __future__ import annotations

import abc
import base64
import hashlib
import hmac
import logging
import time
import uuid
from pathlib import Path

log = logging.getLogger(__name__)

ALLOWED_MIME = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "video/mp4": ".mp4",
}

MAX_UPLOAD_BYTES = 1024 * 1024 * 1024


class StorageError(RuntimeError):
    pass


def build_object_key(tenant_id: uuid.UUID, mime_type: str) -> str:
    """Tenant-prefixed, unguessable key.

    The ``t/<tenant>/`` prefix is enforced by a CHECK constraint on
    media_assets, so a key from one tenant cannot address another's object
    even if it leaks.
    """
    ext = ALLOWED_MIME.get(mime_type)
    if ext is None:
        raise StorageError(f"unsupported mime type: {mime_type}")
    return f"t/{tenant_id}/{uuid.uuid4().hex}{ext}"


class ObjectStore(abc.ABC):
    @abc.abstractmethod
    def presign_put(self, key: str, mime_type: str, expires_in: int) -> str: ...

    @abc.abstractmethod
    def presign_get(self, key: str, expires_in: int) -> str: ...

    @abc.abstractmethod
    async def stat(self, key: str) -> int | None:
        """Byte size if the object exists, else None."""


class LocalObjectStore(ObjectStore):
    """Filesystem backend for development.

    Presigned URLs point at this app's own ``/social/media/{key}`` endpoints
    and carry an HMAC over key, method, and expiry — the same shape as an S3
    presign, so client code does not change between backends.
    """

    def __init__(self, root: Path, secret: str, public_base: str) -> None:
        self._root = root
        self._secret = secret.encode()
        self._base = public_base.rstrip("/")
        self._root.mkdir(parents=True, exist_ok=True)

    def _sign(self, key: str, method: str, expires_at: int) -> str:
        msg = f"{method}\n{key}\n{expires_at}".encode()
        digest = hmac.new(self._secret, msg, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).decode().rstrip("=")

    def verify(self, key: str, method: str, expires_at: int, signature: str) -> bool:
        if expires_at < int(time.time()):
            return False
        return hmac.compare_digest(self._sign(key, method, expires_at), signature)

    def _url(self, key: str, method: str, expires_in: int) -> str:
        expires_at = int(time.time()) + expires_in
        sig = self._sign(key, method, expires_at)
        return f"{self._base}/api/v1/social/media/{key}?expires={expires_at}&sig={sig}"

    def presign_put(self, key: str, mime_type: str, expires_in: int) -> str:
        return self._url(key, "PUT", expires_in)

    def presign_get(self, key: str, expires_in: int) -> str:
        return self._url(key, "GET", expires_in)

    def path_for(self, key: str) -> Path:
        # Reject traversal before the key ever reaches the filesystem.
        if key.startswith("/") or ".." in key.split("/"):
            raise StorageError("illegal object key")
        return self._root / key

    async def stat(self, key: str) -> int | None:
        p = self.path_for(key)
        return p.stat().st_size if p.is_file() else None

    async def write(self, key: str, data: bytes) -> int:
        p = self.path_for(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return len(data)

    async def read(self, key: str) -> bytes:
        p = self.path_for(key)
        if not p.is_file():
            raise StorageError("object not found")
        return p.read_bytes()

    async def delete(self, key: str) -> None:
        p = self.path_for(key)
        p.unlink(missing_ok=True)


class S3ObjectStore(ObjectStore):
    """S3 / Cloudflare R2 backend."""

    def __init__(
        self,
        bucket: str,
        *,
        endpoint_url: str | None = None,
        region: str = "auto",
        access_key: str | None = None,
        secret_key: str | None = None,
    ) -> None:
        try:
            import boto3
        except ImportError as exc:
            raise StorageError(
                "S3 storage requires boto3; install it or use the local backend"
            ) from exc

        self._bucket = bucket
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            region_name=region,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
        )

    def presign_put(self, key: str, mime_type: str, expires_in: int) -> str:
        return self._client.generate_presigned_url(
            "put_object",
            Params={"Bucket": self._bucket, "Key": key, "ContentType": mime_type},
            ExpiresIn=expires_in,
        )

    def presign_get(self, key: str, expires_in: int) -> str:
        return self._client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self._bucket, "Key": key},
            ExpiresIn=expires_in,
        )

    async def delete(self, key: str) -> None:
        import asyncio

        def _rm() -> None:
            import contextlib

            # Already-absent is success; any delete error is a cost leak, not
            # a correctness problem.
            with contextlib.suppress(Exception):
                self._client.delete_object(Bucket=self._bucket, Key=key)

        await asyncio.to_thread(_rm)

    async def stat(self, key: str) -> int | None:
        import asyncio

        def _head() -> int | None:
            try:
                r = self._client.head_object(Bucket=self._bucket, Key=key)
                return int(r["ContentLength"])
            except Exception:  # noqa: BLE001 - 404, auth, and network all mean "absent"
                return None

        # botocore is synchronous and this one does hit the network.
        return await asyncio.to_thread(_head)


def build_store(settings) -> ObjectStore:
    if settings.storage_backend == "s3":
        if not settings.s3_bucket:
            raise StorageError("STORAGE_BACKEND=s3 requires S3_BUCKET")
        return S3ObjectStore(
            settings.s3_bucket,
            endpoint_url=settings.s3_endpoint_url or None,
            region=settings.s3_region,
            access_key=settings.s3_access_key or None,
            secret_key=settings.s3_secret_key or None,
        )
    return LocalObjectStore(
        Path(settings.local_storage_dir),
        settings.jwt_secret,
        settings.public_base_url,
    )
