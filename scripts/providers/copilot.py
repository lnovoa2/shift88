"""
providers.copilot — GitHub Copilot CLI runner adapter.

Uses the models included in the user's GitHub Copilot licence through the
`copilot` CLI in programmatic mode. It authenticates with the local Copilot
login (or COPILOT_GITHUB_TOKEN / GH_TOKEN).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import List, Optional, Tuple

from .base import ProviderAdapter

_COPILOT_COMMAND = (
    "copilot",
    "--model",
    "{{ resolved_model }}",
    "--allow-tool=shell",
    "--allow-tool=write",
    "--allow-all-paths",
    "--allow-tool=codegraph_legacy",
    "--allow-tool=codegraph_target",
    "--additional-mcp-config",
    "@{{ project_root }}/.mcp.json",
    "--add-dir",
    "{{ project_root }}",
    "--no-ask-user",
    "--no-color",
    "--output-format",
    "json",
    "--stream",
    "off",
    "-p",
    "{{ prompt }}",
)

_TOKEN_ENV_KEYS = ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")
_CACHE_TTL_SECONDS = 6 * 3600
_DISCOVERY_TIMEOUT_SECONDS = 25


def _token() -> str:
    for key in _TOKEN_ENV_KEYS:
        value = os.environ.get(key, "").strip()
        if value:
            return value
    return ""


def _identity() -> str:
    """Cache key: models depend on the account, so a different token/login must not reuse the cache."""
    token = _token()
    return hashlib.sha256(token.encode()).hexdigest()[:16] if token else "local-login"


def _cache_path() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "sem" / "copilot_models.json"


def _read_cache() -> Optional[List[Tuple[str, str]]]:
    try:
        data = json.loads(_cache_path().read_text(encoding="utf-8"))
        if data.get("identity") != _identity():
            return None
        if time.time() - float(data.get("fetched_at", 0)) > _CACHE_TTL_SECONDS:
            return None
        models = [(str(m[0]), str(m[1])) for m in data.get("models", [])]
        return models or None
    except (OSError, ValueError, TypeError, IndexError):
        return None


def _write_cache(models: List[Tuple[str, str]]) -> None:
    try:
        path = _cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"fetched_at": time.time(), "identity": _identity(), "models": models}), encoding="utf-8")
    except OSError:
        pass


def _query_copilot_models() -> List[Tuple[str, str]]:
    """Ask the local Copilot CLI (its own login) for the models the licence exposes."""
    executable = shutil.which("copilot")
    if not executable:
        return []
    proc = subprocess.Popen(
        [executable, "--headless", "--stdio", "--no-auto-update", "--log-level", "error"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "models.list", "params": {}}).encode()
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        proc.stdin.flush()
        deadline = time.monotonic() + _DISCOVERY_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            length = 0
            while True:
                line = proc.stdout.readline().decode("utf-8", errors="replace")
                if not line:
                    return []
                if line.lower().startswith("content-length"):
                    length = int(line.split(":", 1)[1])
                if line in ("\r\n", "\n"):
                    break
            message = json.loads(proc.stdout.read(length))
            if message.get("id") != 1:
                continue
            models = (message.get("result") or {}).get("models") or []
            return [(str(m["id"]), str(m.get("name") or m["id"])) for m in models if m.get("id")]
    except (OSError, ValueError, KeyError, AssertionError):
        return []
    finally:
        proc.kill()
        proc.wait()
    return []


def discover_copilot_models() -> List[Tuple[str, str]]:
    """Licence models listed by the Copilot CLI (cached per account). Empty when unavailable."""
    if os.environ.get("SEM_COPILOT_DISCOVERY", "1").strip().lower() in {"0", "false", "no", "off"}:
        return []
    cached = _read_cache()
    if cached:
        return cached
    models = _query_copilot_models()
    if models:
        _write_cache(models)
    return models


class CopilotAdapter(ProviderAdapter):
    """GitHub Copilot CLI runner. Models come from the agent's provider (see llm_settings)."""

    def __init__(self) -> None:
        super().__init__(
            name="copilot",
            label="GitHub Copilot CLI",
            provider="copilot",
            command=_COPILOT_COMMAND,
            default_model="",
            models=[],
        )

    def validate(self, runtime) -> List[str]:
        """Command shape only; credentials depend on the agent's provider (llm_settings)."""
        errors: List[str] = []
        command = list(self.command)
        runner = (runtime.runners or {}).get(self.name)
        if runner is not None and runner.command:
            command = list(runner.command)
        if "--model" not in command or not any("{{ resolved_model }}" in token for token in command):
            errors.append("Copilot runner must pass --model {{ resolved_model }}.")
        if "-p" not in command and "--prompt" not in command:
            errors.append("Copilot runner must run non-interactively with -p {{ prompt }}.")
        return errors
