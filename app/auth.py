"""Password hashing, JWT issuance/verification, and role-based auth dependencies."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.errors import AppError
from app.models import Actor, Role

bearer_scheme = HTTPBearer(auto_error=False)


def hash_password(password: str) -> str:
    """Hash a password using scrypt with a random per-user salt."""
    salt = secrets.token_hex(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt.encode("utf-8"),
        n=2**14,
        r=8,
        p=1,
    )
    return f"scrypt${salt}${derived.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Constant-time verification against a stored scrypt hash."""
    try:
        scheme, salt, expected_hex = stored_hash.split("$", 2)
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt.encode("utf-8"),
        n=2**14,
        r=8,
        p=1,
    )
    return hmac.compare_digest(derived.hex(), expected_hex)


def create_access_token(actor_id: str, role: Role | str) -> str:
    """Create a signed JWT containing actor identity and role."""
    now = datetime.now(timezone.utc)
    role_value = role.value if isinstance(role, Role) else role
    payload = {
        "sub": actor_id,
        "role": role_value,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=settings.jwt_expire_minutes)).timestamp()),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> dict:
    """Decode and validate a JWT, raising 401 AppError on any failure."""
    try:
        return jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
        )
    except jwt.ExpiredSignatureError as exc:
        raise AppError(401, "TOKEN_EXPIRED", "Authentication token has expired.") from exc
    except jwt.InvalidTokenError as exc:
        raise AppError(401, "INVALID_TOKEN", "Invalid authentication token.") from exc


def get_current_actor(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> Actor:
    """FastAPI dependency returning the authenticated Actor from the Bearer JWT."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise AppError(401, "UNAUTHORIZED", "Missing or invalid Authorization header.")

    payload = decode_access_token(credentials.credentials)
    actor_id = payload.get("sub")
    if not actor_id:
        raise AppError(401, "INVALID_TOKEN", "Token is missing subject claim.")

    actor = db.get(Actor, actor_id)
    if actor is None or not actor.is_active:
        raise AppError(401, "UNAUTHORIZED", "Actor not found or inactive.")
    return actor


def require_roles(*allowed_roles: Role) -> Callable[[Actor], Actor]:
    """Dependency factory enforcing that the authenticated actor has an allowed role."""
    allowed_values = {role.value for role in allowed_roles}

    def _dependency(actor: Actor = Depends(get_current_actor)) -> Actor:
        if actor.role not in allowed_values:
            allowed_str = ", ".join(sorted(allowed_values))
            raise AppError(
                403,
                "FORBIDDEN",
                f"Role '{actor.role}' is not permitted. Required role: {allowed_str}.",
            )
        return actor

    return _dependency
