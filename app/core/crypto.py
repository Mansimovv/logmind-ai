"""Authenticated encryption for credentials at rest (AES-256-GCM with key rotation).

Token layout: b"\x01" | len(key_id) (1 byte) | key_id | nonce (12 bytes) | ciphertext+tag.

Associated data binds every ciphertext to the row that owns it, so a ciphertext copied into a
different connection's row fails to decrypt instead of silently leaking that credential there.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_FORMAT_VERSION = 1
_NONCE_BYTES = 12
_KEY_BYTES = 32
_MAX_KEY_ID_LENGTH = 32


class CryptoConfigError(ValueError):
    """The encryption key configuration is malformed."""


class DecryptionError(Exception):
    """A ciphertext could not be authenticated or decrypted."""


def generate_key() -> str:
    """Return a new random key encoded for CREDENTIALS_ENCRYPTION_KEYS."""
    return base64.urlsafe_b64encode(os.urandom(_KEY_BYTES)).decode("ascii")


def _parse_key_spec(spec: str) -> list[tuple[str, bytes]]:
    entries: list[tuple[str, bytes]] = []
    for item in spec.split(","):
        entry = item.strip()
        if not entry:
            continue
        key_id, sep, encoded = entry.partition(":")
        if not sep or not key_id or not encoded:
            raise CryptoConfigError("each key must be formatted as 'key_id:base64key'")
        if len(key_id) > _MAX_KEY_ID_LENGTH or not key_id.isascii():
            raise CryptoConfigError("key ids must be ASCII and at most 32 characters")
        try:
            key = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        except (binascii.Error, ValueError) as exc:
            raise CryptoConfigError(f"key '{key_id}' is not valid base64") from exc
        if len(key) != _KEY_BYTES:
            raise CryptoConfigError(f"key '{key_id}' must decode to exactly 32 bytes")
        entries.append((key_id, key))
    if not entries:
        raise CryptoConfigError("at least one encryption key is required")
    if len({key_id for key_id, _ in entries}) != len(entries):
        raise CryptoConfigError("duplicate key ids in encryption key configuration")
    return entries


class SecretBox:
    def __init__(self, keys: list[tuple[str, bytes]]) -> None:
        self._primary_id = keys[0][0]
        self._ciphers = {key_id: AESGCM(key) for key_id, key in keys}

    @classmethod
    def from_spec(cls, spec: str) -> SecretBox:
        return cls(_parse_key_spec(spec))

    @property
    def primary_key_id(self) -> str:
        return self._primary_id

    def encrypt(self, plaintext: bytes, *, associated_data: bytes) -> bytes:
        nonce = os.urandom(_NONCE_BYTES)
        key_id = self._primary_id.encode("ascii")
        ciphertext = self._ciphers[self._primary_id].encrypt(nonce, plaintext, associated_data)
        return bytes([_FORMAT_VERSION, len(key_id)]) + key_id + nonce + ciphertext

    def decrypt(self, token: bytes, *, associated_data: bytes) -> bytes:
        if len(token) < 2 or token[0] != _FORMAT_VERSION:
            raise DecryptionError("unsupported ciphertext format")
        key_id_length = token[1]
        header_end = 2 + key_id_length
        key_id = token[2:header_end].decode("ascii", errors="replace")
        cipher = self._ciphers.get(key_id)
        if cipher is None:
            raise DecryptionError(f"ciphertext was encrypted with unknown key '{key_id}'")
        nonce = token[header_end : header_end + _NONCE_BYTES]
        ciphertext = token[header_end + _NONCE_BYTES :]
        try:
            return cipher.decrypt(nonce, ciphertext, associated_data)
        except InvalidTag as exc:
            raise DecryptionError("ciphertext failed authentication") from exc

    def key_id_of(self, token: bytes) -> str:
        if len(token) < 2:
            raise DecryptionError("unsupported ciphertext format")
        return token[2 : 2 + token[1]].decode("ascii", errors="replace")

    def encrypt_json(self, data: dict[str, Any], *, associated_data: bytes) -> bytes:
        payload = json.dumps(data, separators=(",", ":"), sort_keys=True).encode("utf-8")
        return self.encrypt(payload, associated_data=associated_data)

    def decrypt_json(self, token: bytes, *, associated_data: bytes) -> dict[str, Any]:
        value = json.loads(self.decrypt(token, associated_data=associated_data))
        if not isinstance(value, dict):
            raise DecryptionError("decrypted payload is not an object")
        return value
