from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import bcrypt
from jose import JWTError, jwt

from .config import settings

__all__ = [
    "ALGORITHM",
    "create_access_token",
    "create_password_reset_token",
    "create_refresh_token",
    "decode_password_reset_token",
    "decode_token",
    "delegated_actor",
    "hash_password",
    "verify_password",
]

ALGORITHM = "HS256"


# ---------------------------------------------------------------------------
# Password hashing  (using bcrypt directly — passlib is unmaintained)
# ---------------------------------------------------------------------------


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return bcrypt.checkpw(plain_password.encode(), hashed_password.encode())


# ---------------------------------------------------------------------------
# JWT tokens
# ---------------------------------------------------------------------------


def create_access_token(
    user_id: str,
    email: str,
    is_admin: bool = False,
    is_guest: bool = False,
    expires_delta: timedelta | None = None,
    actor: str | None = None,
) -> str:
    issued_at = datetime.now(timezone.utc)
    expire = issued_at + (
        expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    payload = {
        "sub": user_id,
        "email": email,
        "is_admin": is_admin,
        "is_guest": is_guest,
        "type": "access",
        # Stamped so a session cut off by a password change or a deactivation can
        # be told from one issued afterwards: `deps._get_user_from_token` refuses
        # any access token whose `iat` predates the user's `password_changed_at`.
        # Access tokens are otherwise stateless and cannot be revoked before exp.
        "iat": issued_at,
        "exp": expire,
    }
    if actor:
        # RFC 8693 §4.1: the token acts for `sub`, but something else holds it —
        # today only the MCP server (`app/services/mcp/dispatch.py`). Signed, so
        # unlike a header a caller cannot add or strip it.
        payload["act"] = {"sub": actor}
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=ALGORITHM)


def delegated_actor(request: object) -> str | None:
    """Who holds the bearer token on *request* on its user's behalf (the `act`
    claim), or None when the user is driving it themselves.

    Read only after the route's own auth dependency has accepted the token, so
    an unreadable token here just means "not delegated". Routes use it to keep
    what must stay with a person — setting a password or PIN — out of reach of
    a connected app, and the audit trail uses it to say who really acted.
    """
    headers = getattr(request, "headers", None)
    auth = headers.get("authorization") if headers is not None else None
    if not auth or auth[:7].lower() != "bearer ":
        return None
    try:
        act = decode_token(auth[7:].strip()).get("act")
    except JWTError:
        return None
    sub = act.get("sub") if isinstance(act, dict) else None
    return sub if isinstance(sub, str) and sub else None


def create_password_reset_token(user_id: str, email: str) -> str:
    issued_at = datetime.now(timezone.utc)
    expire = issued_at + timedelta(minutes=settings.PASSWORD_RESET_EXPIRE_MINUTES)
    payload = {
        "sub": user_id,
        "email": email,
        "type": "reset",
        # A reset token is single-use through this stamp: `reset_password` refuses
        # a token whose `iat` is at or before the user's `password_changed_at`, so
        # once the reset lands (which sets `password_changed_at` to now) the same
        # token can never drive a second change.
        "iat": issued_at,
        "exp": expire,
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=ALGORITHM)


def decode_token(token: str) -> dict:
    """Decode and return token payload. Raises JWTError on failure."""
    return jwt.decode(token, settings.SECRET_KEY, algorithms=[ALGORITHM])


def decode_password_reset_token(token: str) -> dict:
    """Decode a password reset token, validating its type."""
    payload = decode_token(token)
    if payload.get("type") != "reset":
        raise JWTError("Invalid token type")
    return payload


def create_refresh_token() -> tuple[str, str]:
    """Generate a refresh token. Returns (raw_token, token_hash).
    Store the hash in the DB; return the raw token to the client."""
    raw = secrets.token_urlsafe(64)
    h = hashlib.sha256(raw.encode()).hexdigest()
    return raw, h
