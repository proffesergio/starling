"""Pure-unit tests for envelope encryption. No database required."""

import dataclasses

import pytest

from app.crypto import CryptoError, TokenCipher


@pytest.fixture
def keyring() -> dict[str, bytes]:
    import base64

    return {"v1": base64.b64decode(TokenCipher.generate_kek())}


@pytest.fixture
def cipher(keyring) -> TokenCipher:
    return TokenCipher(keyring, "v1")


def test_roundtrip(cipher: TokenCipher) -> None:
    sealed = cipher.seal("page-token-abc", "refresh-xyz")
    access, refresh = cipher.open(sealed)
    assert access == "page-token-abc"
    assert refresh == "refresh-xyz"


def test_ciphertext_does_not_contain_plaintext(cipher: TokenCipher) -> None:
    sealed = cipher.seal("SECRET_TOKEN_VALUE")
    assert b"SECRET_TOKEN_VALUE" not in sealed.access_token_ct


def test_no_refresh_token(cipher: TokenCipher) -> None:
    sealed = cipher.seal("only-access")
    access, refresh = cipher.open(sealed)
    assert access == "only-access"
    assert refresh is None


def test_tampered_ciphertext_is_rejected(cipher: TokenCipher) -> None:
    sealed = cipher.seal("token")
    flipped = sealed.access_token_ct[:-1] + bytes([sealed.access_token_ct[-1] ^ 1])
    with pytest.raises(CryptoError):
        cipher.open(dataclasses.replace(sealed, access_token_ct=flipped))


def test_wrong_kek_cannot_open(keyring) -> None:
    import base64

    sealed = TokenCipher(keyring, "v1").seal("token")
    other = {"v1": base64.b64decode(TokenCipher.generate_kek())}
    with pytest.raises(CryptoError):
        TokenCipher(other, "v1").open(sealed)


def test_rotation_preserves_old_and_rewraps(keyring) -> None:
    import base64

    sealed = TokenCipher(keyring, "v1").seal("token")
    keyring["v2"] = base64.b64decode(TokenCipher.generate_kek())
    rotated = TokenCipher(keyring, "v2")

    # Old row still readable under the extended keyring.
    assert rotated.open(sealed)[0] == "token"

    rewrapped = rotated.rewrap(sealed)
    assert rewrapped.kek_id == "v2"
    # Token ciphertext is untouched; only the wrapped DEK changed.
    assert rewrapped.access_token_ct == sealed.access_token_ct
    assert rotated.open(rewrapped)[0] == "token"


def test_empty_token_rejected(cipher: TokenCipher) -> None:
    with pytest.raises(CryptoError):
        cipher.seal("")


def test_short_kek_rejected() -> None:
    with pytest.raises(CryptoError):
        TokenCipher({"v1": b"too-short"}, "v1")


def test_active_kek_must_be_in_keyring(keyring) -> None:
    with pytest.raises(CryptoError):
        TokenCipher(keyring, "nonexistent")
