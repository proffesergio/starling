"""Unit tests for Meta webhook signature verification. No database required."""

import hashlib
import hmac

from app.routes.webhooks import verify_meta_signature

SECRET = "app-secret-under-test"


def _sign(body: bytes) -> str:
    return "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


def test_valid_signature_accepted() -> None:
    body = b'{"object":"page","entry":[]}'
    assert verify_meta_signature(body, _sign(body), SECRET) is True


def test_signature_over_different_bytes_rejected() -> None:
    body = b'{"object":"page"}'
    other = _sign(b'{"object":"page","tampered":true}')
    assert verify_meta_signature(body, other, SECRET) is False


def test_missing_header_rejected() -> None:
    assert verify_meta_signature(b"{}", None, SECRET) is False


def test_wrong_prefix_rejected() -> None:
    body = b"{}"
    raw = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    assert verify_meta_signature(body, f"sha1={raw}", SECRET) is False


def test_empty_secret_rejected() -> None:
    body = b"{}"
    assert verify_meta_signature(body, _sign(body), "") is False


def test_whitespace_change_breaks_signature() -> None:
    # Signature must be over raw bytes, so re-serialised JSON must not verify.
    original = b'{"a":1,"b":2}'
    reserialised = b'{"a": 1, "b": 2}'
    assert verify_meta_signature(reserialised, _sign(original), SECRET) is False
