"""HS256 JWT helpers backed by PyJWT.

Public API (``AuthError``, ``create_token``, ``verify_token``,
``token_expires_at``) is stable: callers in ``api/dashboard_api.py`` rely on
it and on the ``AuthError`` messages (e.g. ``"token expired"``) for logging.
"""
from __future__ import annotations

import time
import uuid

import jwt as pyjwt

_ALGORITHM = "HS256"
_REQUIRED_CLAIMS = ["exp", "sub"]


class AuthError(Exception):
    pass


def create_token(email: str, secret: str, expires_hours: int = 10) -> str:
    """Issue a signed HS256 session token.

    Args:
        email: Subject of the token (``sub`` claim).
        secret: HMAC signing secret.
        expires_hours: Lifetime in hours (``exp = iat + expires_hours * 3600``).

    Returns:
        The encoded JWT string.
    """
    now = int(time.time())
    payload = {
        "sub": email,
        "iat": now,
        "exp": now + expires_hours * 3600,
        "jti": str(uuid.uuid4()),
    }
    return pyjwt.encode(payload, secret, algorithm=_ALGORITHM)


def verify_token(token: str, secret: str) -> dict:
    """Verify signature, algorithm and expiry of a token.

    Args:
        token: Encoded JWT.
        secret: HMAC signing secret.

    Returns:
        The decoded payload.

    Raises:
        AuthError: ``"token expired"``, ``"invalid signature"``,
            ``"malformed token"`` or ``"invalid token: <reason>"``.
    """
    try:
        return pyjwt.decode(
            token,
            secret,
            algorithms=[_ALGORITHM],
            options={"require": _REQUIRED_CLAIMS},
        )
    except pyjwt.ExpiredSignatureError as exc:
        raise AuthError("token expired") from exc
    except pyjwt.InvalidSignatureError as exc:
        raise AuthError("invalid signature") from exc
    except pyjwt.DecodeError as exc:
        raise AuthError("malformed token") from exc
    except (pyjwt.PyJWTError, ValueError, TypeError) as exc:  # any other PyJWT/validation failure
        raise AuthError(f"invalid token: {exc}") from exc


def token_expires_at(token: str) -> float:
    """Return the exp timestamp without verifying the signature.

    Args:
        token: Encoded JWT (may be expired or signed with another key).

    Returns:
        The ``exp`` claim as epoch seconds, or ``0.0`` if it cannot be read.
    """
    try:
        payload = pyjwt.decode(token, options={"verify_signature": False})
        return float(payload.get("exp", 0))
    except (pyjwt.PyJWTError, ValueError, TypeError):
        return 0.0
