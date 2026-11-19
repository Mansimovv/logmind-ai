"""Password hashing (Argon2id) and access tokens (HS256 JWT)."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

_password_hasher = PasswordHasher()
_JWT_ALGORITHM = "HS256"
_TOKEN_AUDIENCE = "logmind-api"  # noqa: S105 - JWT audience claim, not a secret
# Hash of a random password, verified against when a login names an unknown user so that
# response timing does not reveal which emails exist.
_DUMMY_HASH = _password_hasher.hash(secrets.token_urlsafe(16))


def hash_password(password: str) -> str:
    return _password_hasher.hash(password)


def verify_password(password: str, password_hash: str | None) -> bool:
    try:
        return _password_hasher.verify(password_hash or _DUMMY_HASH, password) and bool(
            password_hash
        )
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def password_needs_rehash(password_hash: str) -> bool:
    return _password_hasher.check_needs_rehash(password_hash)


@dataclass(frozen=True)
class AccessToken:
    token: str
    expires_at: datetime


@dataclass(frozen=True)
class TokenClaims:
    user_id: UUID
    organization_id: UUID


class InvalidTokenError(Exception):
    pass


def create_access_token(
    *, user_id: UUID, organization_id: UUID, secret: str, ttl: timedelta
) -> AccessToken:
    now = datetime.now(UTC)
    expires_at = now + ttl
    payload = {
        "sub": str(user_id),
        "org": str(organization_id),
        "aud": _TOKEN_AUDIENCE,
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
        "jti": secrets.token_hex(8),
    }
    return AccessToken(jwt.encode(payload, secret, algorithm=_JWT_ALGORITHM), expires_at)


def decode_access_token(token: str, *, secret: str) -> TokenClaims:
    try:
        payload = jwt.decode(
            token,
            secret,
            algorithms=[_JWT_ALGORITHM],
            audience=_TOKEN_AUDIENCE,
            options={"require": ["sub", "org", "exp", "iat"]},
        )
        return TokenClaims(user_id=UUID(payload["sub"]), organization_id=UUID(payload["org"]))
    except (jwt.PyJWTError, ValueError, KeyError) as exc:
        raise InvalidTokenError("invalid or expired token") from exc
