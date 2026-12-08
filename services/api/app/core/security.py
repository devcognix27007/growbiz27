from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError

from app.core.config import get_settings

_ph = PasswordHasher()  # Argon2id


def hash_password(pw: str) -> str:
    return _ph.hash(pw)


def verify_password(pw: str, hashed: str) -> bool:
    try:
        return _ph.verify(hashed, pw)
    except (VerifyMismatchError, InvalidHashError):
        return False


def new_opaque_token() -> tuple[str, str]:
    """Returns (token for the client, sha256 hash to store)."""
    t = secrets.token_urlsafe(32)
    return t, sha256(t)


def sha256(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def create_access_token(user_id: str) -> str:
    s = get_settings()
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {"sub": user_id, "iss": s.jwt_issuer, "iat": now, "exp": now + timedelta(minutes=s.access_token_minutes), "typ": "access"},
        s.jwt_secret,
        algorithm="HS256",
    )


def decode_access_token(token: str) -> str:
    s = get_settings()
    data = jwt.decode(token, s.jwt_secret, algorithms=["HS256"], issuer=s.jwt_issuer, options={"require": ["exp", "sub"]})
    if data.get("typ") != "access":
        raise jwt.InvalidTokenError("wrong token type")
    return data["sub"]
