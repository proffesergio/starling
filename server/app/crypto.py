"""Envelope encryption for OAuth tokens.

A random 256-bit data key (DEK) encrypts each token. The DEK is itself
encrypted with a master key (KEK) held outside the database. Postgres stores
only ciphertext, so a database dump or a compromised database role discloses
nothing without the KEK.

Rotating the KEK rewraps DEKs; it does not require re-encrypting tokens.
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

NONCE_BYTES = 12
DEK_BYTES = 32


class CryptoError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class SealedToken:
    """One token's ciphertext plus everything needed to open it."""

    access_token_ct: bytes
    access_token_nonce: bytes
    refresh_token_ct: bytes | None
    refresh_token_nonce: bytes | None
    wrapped_dek: bytes
    dek_nonce: bytes
    kek_id: str


class TokenCipher:
    def __init__(self, keyring: dict[str, bytes], active_kek_id: str) -> None:
        if active_kek_id not in keyring:
            raise CryptoError(f"active kek_id {active_kek_id!r} is not in the keyring")
        for key_id, key in keyring.items():
            if len(key) != DEK_BYTES:
                raise CryptoError(f"KEK {key_id!r} must be exactly 32 bytes")
        self._keyring = keyring
        self._active = active_kek_id

    @classmethod
    def from_env(
        cls, env_var: str = "TOKEN_KEK", active_var: str = "TOKEN_KEK_ID"
    ) -> TokenCipher:
        """Build from ``TOKEN_KEK`` — one or more ``id:base64key`` pairs.

        Multiple entries let an old KEK stay available for decryption while a
        new one becomes active for writes.
        """
        raw = os.environ.get(env_var, "").strip()
        if not raw:
            raise CryptoError(f"{env_var} is not set")

        keyring: dict[str, bytes] = {}
        for chunk in raw.split(","):
            chunk = chunk.strip()
            if not chunk:
                continue
            if ":" not in chunk:
                raise CryptoError(f"{env_var} entries must be 'id:base64key'")
            key_id, b64 = chunk.split(":", 1)
            try:
                keyring[key_id.strip()] = base64.b64decode(b64.strip(), validate=True)
            except Exception as exc:
                raise CryptoError(f"KEK {key_id!r} is not valid base64") from exc

        active = os.environ.get(active_var, "").strip() or next(iter(keyring))
        return cls(keyring, active)

    @staticmethod
    def generate_kek() -> str:
        return base64.b64encode(os.urandom(DEK_BYTES)).decode()

    def seal(self, access_token: str, refresh_token: str | None = None) -> SealedToken:
        if not access_token:
            raise CryptoError("access_token must not be empty")

        dek = os.urandom(DEK_BYTES)
        aes = AESGCM(dek)

        access_nonce = os.urandom(NONCE_BYTES)
        access_ct = aes.encrypt(access_nonce, access_token.encode(), None)

        refresh_ct = refresh_nonce = None
        if refresh_token:
            refresh_nonce = os.urandom(NONCE_BYTES)
            refresh_ct = aes.encrypt(refresh_nonce, refresh_token.encode(), None)

        kek = AESGCM(self._keyring[self._active])
        dek_nonce = os.urandom(NONCE_BYTES)
        # The key id is authenticated so a wrapped DEK cannot be replayed
        # against a different KEK generation.
        wrapped = kek.encrypt(dek_nonce, dek, self._active.encode())

        return SealedToken(
            access_token_ct=access_ct,
            access_token_nonce=access_nonce,
            refresh_token_ct=refresh_ct,
            refresh_token_nonce=refresh_nonce,
            wrapped_dek=wrapped,
            dek_nonce=dek_nonce,
            kek_id=self._active,
        )

    def open(self, sealed: SealedToken) -> tuple[str, str | None]:
        kek_bytes = self._keyring.get(sealed.kek_id)
        if kek_bytes is None:
            raise CryptoError(
                f"KEK {sealed.kek_id!r} is not available; cannot decrypt"
            )
        try:
            dek = AESGCM(kek_bytes).decrypt(
                sealed.dek_nonce, sealed.wrapped_dek, sealed.kek_id.encode()
            )
            aes = AESGCM(dek)
            access = aes.decrypt(
                sealed.access_token_nonce, sealed.access_token_ct, None
            ).decode()
            refresh = None
            if sealed.refresh_token_ct and sealed.refresh_token_nonce:
                refresh = aes.decrypt(
                    sealed.refresh_token_nonce, sealed.refresh_token_ct, None
                ).decode()
        except InvalidTag as exc:
            raise CryptoError("token decryption failed: wrong key or tampered data") from exc
        return access, refresh

    def rewrap(self, sealed: SealedToken) -> SealedToken:
        """Move a row onto the active KEK without touching token ciphertext."""
        if sealed.kek_id == self._active:
            return sealed

        old = self._keyring.get(sealed.kek_id)
        if old is None:
            raise CryptoError(f"KEK {sealed.kek_id!r} unavailable; cannot rewrap")

        dek = AESGCM(old).decrypt(
            sealed.dek_nonce, sealed.wrapped_dek, sealed.kek_id.encode()
        )
        new_nonce = os.urandom(NONCE_BYTES)
        new_wrapped = AESGCM(self._keyring[self._active]).encrypt(
            new_nonce, dek, self._active.encode()
        )
        return SealedToken(
            access_token_ct=sealed.access_token_ct,
            access_token_nonce=sealed.access_token_nonce,
            refresh_token_ct=sealed.refresh_token_ct,
            refresh_token_nonce=sealed.refresh_token_nonce,
            wrapped_dek=new_wrapped,
            dek_nonce=new_nonce,
            kek_id=self._active,
        )
