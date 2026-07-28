import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import Settings, get_settings
from .errors import ProblemException

_bearer = HTTPBearer(auto_error=False)

PrincipalKind = Literal["device", "operator"]


@dataclass(frozen=True, slots=True)
class Principal:
    kind: PrincipalKind
    subject_id: uuid.UUID
    tenant_id: uuid.UUID
    token_version: int
    tenant_epoch: int


def hash_fingerprint(raw: str, settings: Settings) -> bytes:
    """Salted hash of a device-supplied identifier.

    Uses HMAC rather than a bare digest so a leaked database cannot be
    brute-forced against the small space of plausible identifiers without
    also compromising the salt.
    """
    return hmac.new(
        settings.fingerprint_salt.encode(), raw.encode(), hashlib.sha256
    ).digest()


def hash_enrollment_code(code: str) -> bytes:
    return hashlib.sha256(code.strip().encode()).digest()


_password_hasher = PasswordHasher()


def hash_password(plaintext: str) -> str:
    return _password_hasher.hash(plaintext)


def verify_password(stored_hash: str, plaintext: str) -> bool:
    try:
        _password_hasher.verify(stored_hash, plaintext)
        return True
    except (VerifyMismatchError, InvalidHashError, VerificationError):
        return False


def generate_enrollment_code() -> str:
    return secrets.token_urlsafe(24)


def issue_admin_token(admin_id: uuid.UUID, settings: Settings) -> tuple[str, int]:
    """Platform-admin token. Carries no tenant: this principal is deliberately
    unable to name a tenant scope, so tenant-scoped queries have nothing to
    bind to even if one were reached."""
    ttl = settings.operator_token_ttl_seconds
    now = datetime.now(UTC)
    payload = {
        "iss": settings.jwt_issuer,
        "sub": str(admin_id),
        "knd": "platform_admin",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl)).timestamp()),
        "jti": secrets.token_urlsafe(12),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm), ttl


def issue_token(
    *,
    kind: PrincipalKind,
    subject_id: uuid.UUID,
    tenant_id: uuid.UUID,
    token_version: int,
    tenant_epoch: int,
    settings: Settings,
) -> tuple[str, int]:
    ttl = (
        settings.device_token_ttl_seconds
        if kind == "device"
        else settings.operator_token_ttl_seconds
    )
    now = datetime.now(UTC)
    payload = {
        "iss": settings.jwt_issuer,
        "sub": str(subject_id),
        "tid": str(tenant_id),
        "knd": kind,
        "tv": token_version,
        "te": tenant_epoch,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl)).timestamp()),
        "jti": secrets.token_urlsafe(12),
    }
    token = jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)
    return token, ttl


def _decode(token: str, settings: Settings) -> Principal:
    try:
        claims = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
            issuer=settings.jwt_issuer,
            options={"require": ["exp", "iat", "sub", "iss"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise ProblemException(401, "Token expired", "The credential has expired.") from exc
    except jwt.InvalidTokenError as exc:
        raise ProblemException(401, "Invalid token", "The credential is not valid.") from exc

    kind = claims.get("knd")
    if kind not in ("device", "operator"):
        raise ProblemException(401, "Invalid token", "Unrecognised principal kind.")

    try:
        return Principal(
            kind=kind,
            subject_id=uuid.UUID(claims["sub"]),
            tenant_id=uuid.UUID(claims["tid"]),
            token_version=int(claims["tv"]),
            tenant_epoch=int(claims["te"]),
        )
    except (KeyError, ValueError) as exc:
        raise ProblemException(401, "Invalid token", "Malformed claims.") from exc


async def _authenticate(request: Request, token: str) -> Principal:
    settings: Settings = request.app.state.settings
    principal = _decode(token, settings)
    db = request.app.state.db

    # Revocation check: a token stays valid only while its version still
    # matches the live row, so suspending a device takes effect immediately
    # rather than at token expiry.
    if principal.kind == "device":
        row = await db.fetchrow(
            """
            SELECT d.token_version, d.status, t.token_epoch, t.status AS tenant_status
              FROM devices d JOIN tenants t ON t.id = d.tenant_id
             WHERE d.id = $1 AND d.tenant_id = $2
            """,
            principal.subject_id,
            principal.tenant_id,
        )
    else:
        row = await db.fetchrow(
            """
            SELECT 1 AS token_version, CASE WHEN u.is_active THEN 'active'
                                            ELSE 'suspended' END AS status,
                   t.token_epoch, t.status AS tenant_status
              FROM users u JOIN tenants t ON t.id = u.tenant_id
             WHERE u.id = $1 AND u.tenant_id = $2
            """,
            principal.subject_id,
            principal.tenant_id,
        )

    if row is None:
        raise ProblemException(401, "Unknown principal", "Subject no longer exists.")
    if row["token_epoch"] != principal.tenant_epoch:
        raise ProblemException(401, "Token revoked", "Tenant credentials were rotated.")
    if principal.kind == "device" and row["token_version"] != principal.token_version:
        raise ProblemException(401, "Token revoked", "Device credential was rotated.")
    if row["status"] not in ("active", "pending"):
        raise ProblemException(403, "Principal disabled", f"Status is {row['status']}.")
    if row["tenant_status"] in ("suspended",):
        raise ProblemException(403, "Tenant suspended", "Tenant access is suspended.")

    return principal


async def current_principal(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
    settings: Settings = Depends(get_settings),
) -> Principal:
    if creds is None or not creds.credentials:
        raise ProblemException(401, "Not authenticated", "Bearer token required.")
    return await _authenticate(request, creds.credentials)


async def current_device(
    principal: Principal = Depends(current_principal),
) -> Principal:
    if principal.kind != "device":
        raise ProblemException(
            403, "Device credential required", "Operator tokens cannot poll for work."
        )
    return principal


async def current_operator(
    principal: Principal = Depends(current_principal),
) -> Principal:
    if principal.kind != "operator":
        raise ProblemException(
            403, "Operator credential required", "Device tokens cannot access the console."
        )
    return principal


async def current_platform_admin(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
    settings: Settings = Depends(get_settings),
) -> uuid.UUID:
    """Authenticate a platform admin. Returns only the admin id — there is no
    tenant to return, which is the point."""
    if creds is None or not creds.credentials:
        raise ProblemException(401, "Not authenticated", "Bearer token required.")
    try:
        claims = jwt.decode(
            creds.credentials,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
            issuer=settings.jwt_issuer,
            options={"require": ["exp", "iat", "sub", "iss"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise ProblemException(401, "Token expired", "The credential has expired.") from exc
    except jwt.InvalidTokenError as exc:
        raise ProblemException(401, "Invalid token", "The credential is not valid.") from exc

    if claims.get("knd") != "platform_admin":
        raise ProblemException(
            403, "Admin credential required", "This route is platform-admin only."
        )
    try:
        admin_id = uuid.UUID(claims["sub"])
    except (KeyError, ValueError) as exc:
        raise ProblemException(401, "Invalid token", "Malformed claims.") from exc

    row = await request.app.state.db.fetchrow(
        "SELECT is_active FROM platform_admins WHERE id = $1", admin_id
    )
    if row is None or not row["is_active"]:
        raise ProblemException(403, "Admin disabled", "This admin account is not active.")
    return admin_id
