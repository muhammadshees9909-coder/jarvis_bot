"""Authentication helpers for JARVIS user accounts.

Keeps all password/JWT logic in one small module so the API layer stays thin:

* Passwords are hashed with **bcrypt** (never stored or logged in plain text).
* Sessions use short-to-medium-lived **JWT** (HS256) bearer tokens signed with
  ``SECRET_KEY``; the dashboard stores the token in ``localStorage`` and sends
  it as ``Authorization: Bearer <token>``.

The FastAPI dependencies (:func:`current_user_optional`, :func:`current_user`)
resolve the caller from that header. Anonymous callers (the Chrome extension
widget, a logged-out dashboard) are allowed on the chat endpoints — they simply
get ``None`` as the user, exactly like before accounts existed.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import bcrypt
import jwt
from fastapi import Header, HTTPException

from config.settings import JWT_ALGORITHM, JWT_EXPIRE_HOURS, SECRET_KEY
from services import database

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# bcrypt only reads the first 72 bytes; longer input is silently truncated so a
# very long password can never raise on bcrypt 5.x.
_BCRYPT_MAX_BYTES = 72


def _to_bytes(raw: str) -> bytes:
    return raw.encode("utf-8")[:_BCRYPT_MAX_BYTES]


# ---------------------------------------------------------------------------
# Password hashing
# ---------------------------------------------------------------------------
def hash_password(password: str) -> str:
    """Return a bcrypt hash for *password*."""
    return bcrypt.hashpw(_to_bytes(password), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    """Constant-time check of *password* against a stored bcrypt hash."""
    if not password_hash:
        return False
    try:
        return bcrypt.checkpw(_to_bytes(password), password_hash.encode("utf-8"))
    except (ValueError, TypeError):
        return False


def normalize_email(email: str) -> str:
    """Lower-case and trim an email so accounts are case-insensitive."""
    return (email or "").strip().lower()


def validate_credentials(email: str, password: str) -> Optional[str]:
    """Return an error message when the signup input is invalid, else ``None``."""
    if not _EMAIL_RE.match(normalize_email(email)):
        return "Please enter a valid email address."
    if len(password or "") < 6:
        return "Password must be at least 6 characters long."
    return None


# ---------------------------------------------------------------------------
# JWT session tokens
# ---------------------------------------------------------------------------
def create_access_token(user_id: str) -> str:
    """Sign a bearer token for *user_id*."""
    now = datetime.now(timezone.utc)
    payload = {
        "sub": user_id,
        "iat": now,
        "exp": now + timedelta(hours=JWT_EXPIRE_HOURS),
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=JWT_ALGORITHM)


def decode_access_token(token: str) -> Optional[str]:
    """Return the user id inside *token*, or ``None`` when it is invalid/expired."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[JWT_ALGORITHM])
    except jwt.PyJWTError:
        return None
    user_id = payload.get("sub")
    return user_id if isinstance(user_id, str) else None


# ---------------------------------------------------------------------------
# FastAPI dependencies
# ---------------------------------------------------------------------------
def _extract_bearer(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    parts = authorization.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return None


def current_user_optional(
    authorization: Optional[str] = Header(default=None),
) -> Optional[Dict[str, Any]]:
    """Resolve the caller from the Authorization header, or ``None``.

    Never raises: a missing/expired token simply means "anonymous", which keeps
    the extension widget and the public chat endpoint working exactly as before.
    """
    token = _extract_bearer(authorization)
    if not token:
        return None
    user_id = decode_access_token(token)
    if not user_id:
        return None
    user = database.get_user_by_id(user_id)
    if user is None:
        return None
    return {"id": user["id"], "email": user["email"], "name": user.get("name")}


def current_user(
    authorization: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """Require a valid account; raise HTTP 401 otherwise."""
    user = current_user_optional(authorization)
    if user is None:
        raise HTTPException(status_code=401, detail="Not authenticated.")
    return user
