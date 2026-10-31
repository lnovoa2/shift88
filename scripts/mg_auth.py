from __future__ import annotations

import json
import time
from pathlib import Path

_AUTH_FILE = Path.home() / ".mg" / "auth.json"


def load_token() -> str | None:
    try:
        data = json.loads(_AUTH_FILE.read_text(encoding="utf-8"))
        token = str(data.get("token") or "")
        expires_at = float(data.get("expires_at_epoch") or 0)
        if token and expires_at > time.time():
            return token
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return None


def save_token(email: str, token: str, expires_at_epoch: float) -> None:
    _AUTH_FILE.parent.mkdir(parents=True, exist_ok=True)
    _AUTH_FILE.write_text(
        json.dumps({"email": email, "token": token, "expires_at_epoch": expires_at_epoch}, indent=2)
        + "\n",
        encoding="utf-8",
    )
    _AUTH_FILE.chmod(0o600)


def clear_token() -> None:
    try:
        _AUTH_FILE.unlink()
    except OSError:
        pass


def is_authenticated() -> bool:
    return load_token() is not None


def current_email() -> str | None:
    try:
        data = json.loads(_AUTH_FILE.read_text(encoding="utf-8"))
        token = str(data.get("token") or "")
        expires_at = float(data.get("expires_at_epoch") or 0)
        if token and expires_at > time.time():
            return str(data.get("email") or "")
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return None
