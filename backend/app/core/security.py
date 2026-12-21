"""Signed session cookies. The cookie carries only the user id, never a GitHub token."""

import hashlib
import hmac
from uuid import UUID

from itsdangerous import BadSignature, URLSafeTimedSerializer

SESSION_COOKIE = "session"
OAUTH_STATE_COOKIE = "oauth_state"
SESSION_MAX_AGE_SECONDS = 7 * 24 * 3600
OAUTH_STATE_MAX_AGE_SECONDS = 600
MIN_SECRET_LENGTH = 32


class AuthNotConfiguredError(Exception):
    """SESSION_SECRET is missing or too short, so sign-in cannot be offered safely."""


def _check(secret: str) -> str:
    if len(secret) < MIN_SECRET_LENGTH:
        raise AuthNotConfiguredError(
            f"SESSION_SECRET must be at least {MIN_SECRET_LENGTH} characters"
        )
    return secret


def derive_key(secret: str, purpose: str) -> str:
    """A separate key per purpose, so one signed value can never be replayed as another."""
    return hmac.new(_check(secret).encode(), purpose.encode(), hashlib.sha256).hexdigest()


def _serializer(secret: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(derive_key(secret, "session-cookie"), salt="session-v1")


def issue_session(user_id: UUID, secret: str) -> str:
    return _serializer(secret).dumps(str(user_id))


def read_session(
    cookie: str | None, secret: str, max_age: int = SESSION_MAX_AGE_SECONDS
) -> UUID | None:
    """The user id in a valid, unexpired cookie, else None."""
    serializer = _serializer(secret)  # fail on a missing/weak secret even when there is no cookie
    if not cookie:
        return None
    try:
        return UUID(serializer.loads(cookie, max_age=max_age))
    except (BadSignature, ValueError):
        return None
