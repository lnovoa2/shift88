"""
llm_settings — GitHub Copilot credentials managed from the dashboard.

GitHub Copilot is the only runner and provider; ``runner_env`` builds the
environment of each agent command. Credentials come from:

  1. values saved from the dashboard (Agents & Stack -> AI providers), stored in
     ``<project>/output/config/llm/providers.json`` (mode 0600, never returned by the API);
  2. otherwise ``.env`` / ``.env.local`` / the process environment, as before.

``apply_to_env()`` copies the dashboard values into ``os.environ`` so every
consumer (engine, module ordering, checks, Copilot model discovery) sees them
without further changes. ``env_config.load_project_env`` calls it after reading
``.env``.

GitHub Copilot can be connected with the GitHub device flow (URL + code shown in
the dashboard, ported from the ``copilot`` stash) or by pasting a token. The
Copilot CLI accepts OAuth (gho_), GitHub App user (ghu_) and fine-grained
(github_pat_) tokens; classic ``ghp_`` tokens are rejected.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import config_store
from error_groups import BEST_EFFORT

SETTINGS_DIR_ENV = "SEM_LLM_SETTINGS_DIR"
SETTINGS_FILE = "providers.json"
COPILOT_MODELS_CACHE = "copilot-models.json"

COPILOT_TOKEN_ENV = "COPILOT_GITHUB_TOKEN"
_COPILOT_TOKEN_ENVS = ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")

PROVIDER_LABELS = {"copilot": "GitHub Copilot"}

COPILOT_CLIENT_ID = os.environ.get("COPILOT_CLIENT_ID", "Iv1.b507a08c87ecfe98")
GITHUB_WEB = os.environ.get("COPILOT_GITHUB_WEB", "https://github.com")
GITHUB_API = os.environ.get("COPILOT_GITHUB_API", "https://api.github.com")
USER_AGENT = "shift88"
COPILOT_MODELS_TTL_SECONDS = 1800

_LOCK = threading.RLock()
# Environment values that existed before the dashboard values were applied,
# restored when a dashboard value is removed.
_ORIGINAL_ENV: Dict[str, Optional[str]] = {}
# Values this module wrote into os.environ (to tell them apart from later changes).
_APPLIED: Dict[str, str] = {}
_ACTIVE_ROOT: Optional[Path] = None


class LLMSettingsError(RuntimeError):
    """Problem with a message that can be shown to the user as is."""


# ── Storage ─────────────────────────────────────────────────────────────────

def settings_dir(project_root: Path) -> Path:
    raw = os.environ.get(SETTINGS_DIR_ENV, "").strip()
    if raw:
        path = Path(raw).expanduser()
        return path if path.is_absolute() else Path(project_root) / path
    path = Path(project_root) / "output" / "config" / "llm"
    _migrate_legacy_settings(Path(project_root), path)
    return path


_MIGRATED: set = set()


def _migrate_legacy_settings(project_root: Path, target: Path) -> None:
    """One-time copy of the former ``state/llm`` folder into ``output/config/llm`` (private permissions)."""
    key = str(target)
    if key in _MIGRATED:
        return
    _MIGRATED.add(key)
    legacy = project_root / "state" / "llm"
    if not legacy.is_dir() or target.exists():
        return
    try:
        shutil.copytree(legacy, target)
        os.chmod(target, 0o700)
        for item in target.rglob("*"):
            os.chmod(item, 0o700 if item.is_dir() else 0o600)
    except OSError:
        pass


def _settings_path(project_root: Path) -> Path:
    return settings_dir(project_root) / SETTINGS_FILE


def load_settings(project_root: Path) -> Dict[str, Any]:
    """Provider settings and credentials, read from the shift88 database."""
    try:
        data = config_store.get_setting(Path(project_root), config_store.NS_LLM, config_store.LLM_SETTINGS_KEY, {})
    except BEST_EFFORT:  # noqa: BLE001 - an unreadable database behaves like no settings
        return {}
    return data if isinstance(data, dict) else {}


def _section(data: Dict[str, Any], name: str) -> Dict[str, str]:
    value = data.get(name)
    if not isinstance(value, dict):
        return {}
    return {str(k): str(v) for k, v in value.items() if v is not None}


def _write_private_json(path: Path, data: Dict[str, Any]) -> None:
    """Atomic write readable only by the owner (secrets)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _update_section(project_root: Path, name: str, values: Optional[Dict[str, str]]) -> None:
    with _LOCK:
        data = load_settings(project_root)
        if values:
            data[name] = {**values, "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        else:
            data.pop(name, None)
        config_store.set_settings(Path(project_root), config_store.NS_LLM, {config_store.LLM_SETTINGS_KEY: data}, secret=True)
        apply_to_env(project_root)


# ── Environment ─────────────────────────────────────────────────────────────

def _desired_env(project_root: Path) -> Dict[str, str]:
    data = load_settings(project_root)
    copilot = _section(data, "copilot")
    desired: Dict[str, str] = {}
    if copilot.get("github_token"):
        desired[COPILOT_TOKEN_ENV] = copilot["github_token"]
    return desired


def apply_to_env(project_root: Path, restore_missing: bool = True) -> List[str]:
    """Copy the dashboard values into ``os.environ`` (they win over ``.env``).

    With ``restore_missing`` a value removed from the dashboard gives back the
    value the process had before (normally the one from ``.env``). Returns the
    variable names currently provided by the dashboard.
    """
    global _ACTIVE_ROOT
    with _LOCK:
        _ACTIVE_ROOT = Path(project_root)
        desired = _desired_env(project_root)
        if _section(load_settings(project_root), "copilot").get("disconnected"):
            for key in _COPILOT_TOKEN_ENVS:
                os.environ.pop(key, None)
        if restore_missing:
            for key in [k for k in _ORIGINAL_ENV if k not in desired]:
                original = _ORIGINAL_ENV.pop(key)
                applied = _APPLIED.pop(key, None)
                if os.environ.get(key) != applied:
                    continue  # changed by someone else since: leave it alone
                if original is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = original
        for key, value in desired.items():
            if key not in _ORIGINAL_ENV or os.environ.get(key) != _APPLIED.get(key):
                _ORIGINAL_ENV[key] = os.environ.get(key)
            os.environ[key] = value
            _APPLIED[key] = value
        return sorted(desired)


def apply_if_configured(project_root: Path) -> None:
    """Hook for ``load_project_env``: apply only when this root has dashboard settings."""
    if config_store.db_path(Path(project_root)).is_file() or _settings_path(project_root).is_file():
        apply_to_env(project_root, restore_missing=False)


def active_root() -> Path:
    if _ACTIVE_ROOT is not None:
        return _ACTIVE_ROOT
    return Path(os.environ.get("SEM_PROJECT_ROOT") or Path(__file__).resolve().parents[1])


def _env_value(key: str) -> str:
    """Value from the environment that is NOT the dashboard one (``.env`` or process env)."""
    if key in _ORIGINAL_ENV and key in _APPLIED and os.environ.get(key) == _APPLIED[key]:
        return str(_ORIGINAL_ENV[key] or "").strip()
    return os.environ.get(key, "").strip()


# ── HTTP ────────────────────────────────────────────────────────────────────

def _http(method: str, url: str, headers: Optional[Dict[str, str]] = None,
          body: Any = None, timeout: float = 30) -> Tuple[int, bytes]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read() or b""
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise LLMSettingsError(f"Cannot connect to {urllib.parse.urlsplit(url).netloc}: {reason}")


def _json(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None


# ── GitHub Copilot ──────────────────────────────────────────────────────────

def copilot_config(project_root: Path) -> Dict[str, str]:
    stored = _section(load_settings(project_root), "copilot")
    if stored.get("disconnected"):
        return {"token": "", "source": "", "account": "", "method": ""}
    if stored.get("github_token"):
        return {"token": stored["github_token"], "source": "dashboard",
                "account": stored.get("account", ""), "method": stored.get("method", "token")}
    for key in _COPILOT_TOKEN_ENVS:
        value = _env_value(key)
        if value:
            return {"token": value, "source": "env", "account": "", "method": key}
    return {"token": "", "source": "", "account": "", "method": ""}


def copilot_token_error(token: str) -> str:
    token = str(token or "").strip()
    if not token:
        return "The token is empty."
    if re.search(r"\s", token):
        return "The token contains spaces; paste it again without quotes."
    if token.startswith("ghp_"):
        return ("Classic personal access tokens (ghp_) are not supported by the Copilot CLI. Use a fine-grained "
                "token (github_pat_) with the 'Copilot Requests' permission, or connect with GitHub.")
    if not re.match(r"^(github_pat_|gho_|ghu_)[A-Za-z0-9_]{10,}$", token):
        return "Unrecognised token. Use a fine-grained token (github_pat_…) or connect with GitHub."
    return ""


def github_account(token: str, timeout: float = 15) -> str:
    """GitHub login of the token owner ("" when it cannot be read)."""
    try:
        status, raw = _http("GET", f"{GITHUB_API}/user", {
            "Authorization": f"token {token}", "Accept": "application/json", "User-Agent": USER_AGENT,
        }, timeout=timeout)
    except LLMSettingsError:
        return ""
    data = _json(raw)
    return str(data.get("login") or "") if status == 200 and isinstance(data, dict) else ""


def save_copilot_token(project_root: Path, token: str, method: str = "token", account: Optional[str] = None) -> str:
    token = str(token or "").strip()
    error = copilot_token_error(token)
    if error:
        raise LLMSettingsError(error)
    login = github_account(token) if account is None else account
    _update_section(project_root, "copilot", {"github_token": token, "method": method, "account": login})
    _reset_copilot_models_cache(project_root)
    return login


def clear_copilot(project_root: Path) -> bool:
    """Disconnect: drop the saved token and ignore any token from .env until a new connection."""
    existed = bool(copilot_config(project_root)["token"])
    _update_section(project_root, "copilot", {"disconnected": "1"})
    _reset_copilot_models_cache(project_root)
    return existed


def _copilot_cache_path(project_root: Path) -> Path:
    return settings_dir(project_root) / COPILOT_MODELS_CACHE


def _copilot_identity(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _reset_copilot_models_cache(project_root: Optional[Path] = None) -> None:
    paths = [_copilot_cache_path(Path(project_root) if project_root else active_root())]
    try:
        from providers import copilot as copilot_provider

        paths.append(copilot_provider._cache_path())
    except ImportError:
        pass
    for path in paths:
        try:
            path.unlink()
        except OSError:
            pass


def _fetch_copilot_models(token: str) -> List[Dict[str, Any]]:
    """Models listed by the Copilot CLI for this token."""
    from providers import copilot as copilot_cli

    previous = os.environ.get(COPILOT_TOKEN_ENV)
    os.environ[COPILOT_TOKEN_ENV] = token
    try:
        models = [{"id": model_id, "label": label} for model_id, label in copilot_cli.discover_copilot_models()]
    finally:
        if previous is None:
            os.environ.pop(COPILOT_TOKEN_ENV, None)
        else:
            os.environ[COPILOT_TOKEN_ENV] = previous
    if not models:
        raise LLMSettingsError("GitHub Copilot returned no model for this account.")
    return models


def cached_copilot_models(project_root: Optional[Path] = None) -> Optional[List[Tuple[str, str]]]:
    """Last Copilot catalogue for the current token (any age), or None."""
    root = Path(project_root) if project_root else active_root()
    token = copilot_config(root)["token"]
    if not token:
        return None
    try:
        data = json.loads(_copilot_cache_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if data.get("identity") != _copilot_identity(token):
        return None
    models = [(str(m.get("id")), str(m.get("label") or m.get("id"))) for m in data.get("models") or []
              if isinstance(m, dict) and m.get("id")]
    return models or None


def copilot_models(project_root: Path, refresh: bool = False) -> Dict[str, Any]:
    """Models of the user's Copilot licence (cached per account). Nothing bundled."""
    token = copilot_config(project_root)["token"]
    if not token:
        return {"models": [], "source": "none", "error": "You are not logged in to GitHub Copilot."}
    identity = _copilot_identity(token)
    cache_path = _copilot_cache_path(project_root)
    if not refresh:
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            fresh = time.time() - float(cached.get("fetched_at") or 0) < COPILOT_MODELS_TTL_SECONDS
            if cached.get("identity") == identity and fresh and cached.get("models"):
                return {"models": cached["models"], "source": "cache", "error": ""}
        except (OSError, ValueError, TypeError):
            pass
    try:
        models = _fetch_copilot_models(token)
    except LLMSettingsError as exc:
        stale = cached_copilot_models(project_root)
        if stale:
            return {"models": [{"id": i, "label": label} for i, label in stale], "source": "cache", "error": str(exc)}
        return {"models": [], "source": "none", "error": str(exc)}
    try:
        _write_private_json(cache_path, {"fetched_at": time.time(), "identity": identity, "models": models})
    except OSError:
        pass
    return {"models": models, "source": "live", "error": ""}


# Device flow: the device code never leaves the server; the browser gets a flow id.
_FLOWS: Dict[str, Dict[str, Any]] = {}
_FLOWS_LOCK = threading.Lock()


def start_copilot_login() -> Dict[str, Any]:
    status, raw = _http("POST", f"{GITHUB_WEB}/login/device/code", {
        "Accept": "application/json", "Content-Type": "application/json", "User-Agent": USER_AGENT,
    }, body={"client_id": COPILOT_CLIENT_ID, "scope": "read:user"})
    data = _json(raw) or {}
    if status != 200 or not isinstance(data, dict) or not data.get("device_code"):
        raise LLMSettingsError(f"GitHub did not start the sign-in (HTTP {status}).")
    flow_id = secrets.token_urlsafe(16)
    interval = int(data.get("interval") or 5)
    expires_in = int(data.get("expires_in") or 900)
    with _FLOWS_LOCK:
        now = time.time()
        for key in [k for k, v in _FLOWS.items() if v["expires_at"] < now]:
            _FLOWS.pop(key, None)
        _FLOWS[flow_id] = {"device_code": str(data["device_code"]), "interval": interval,
                           "expires_at": now + expires_in, "next_poll": now + interval,
                           "status": "pending", "message": ""}
    return {"flow_id": flow_id, "user_code": str(data.get("user_code") or ""),
            "verification_uri": str(data.get("verification_uri") or f"{GITHUB_WEB}/login/device"),
            "interval": interval, "expires_in": expires_in}


def poll_copilot_login(project_root: Path, flow_id: str) -> Dict[str, Any]:
    """Poll GitHub at most once per interval; stores the token when authorised."""
    with _FLOWS_LOCK:
        flow = _FLOWS.get(flow_id)
    if flow is None:
        return {"status": "unknown", "message": "Unknown or finished sign-in. Start it again."}
    if flow["status"] != "pending":
        return {"status": flow["status"], "message": flow["message"], "interval": flow["interval"]}
    now = time.time()
    if now > flow["expires_at"]:
        flow.update(status="expired", message="The code expired before it was authorised. Start the sign-in again.")
        return {"status": "expired", "message": flow["message"], "interval": flow["interval"]}
    if now < flow["next_poll"]:
        return {"status": "pending", "message": "", "interval": flow["interval"]}
    try:
        status, raw = _http("POST", f"{GITHUB_WEB}/login/oauth/access_token", {
            "Accept": "application/json", "Content-Type": "application/json", "User-Agent": USER_AGENT,
        }, body={"client_id": COPILOT_CLIENT_ID, "device_code": flow["device_code"],
                 "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
        result = _json(raw) or {}
    except LLMSettingsError as exc:
        status, result = 0, {"error": "authorization_pending", "error_description": str(exc)}
    flow["next_poll"] = time.time() + flow["interval"]
    token = str(result.get("access_token") or "") if isinstance(result, dict) else ""
    error = str(result.get("error") or "") if isinstance(result, dict) else ""
    if token:
        try:
            account = save_copilot_token(project_root, token, method="device")
        except LLMSettingsError as exc:
            flow.update(status="error", message=str(exc))
        else:
            flow.update(status="authorized", message=f"Connected as {account}" if account else "Connected")
    elif error in ("authorization_pending", ""):
        if not error and status not in (0, 200):
            flow.update(status="error", message=f"GitHub answered HTTP {status}.")
    elif error == "slow_down":
        flow["interval"] = int(result.get("interval") or flow["interval"] + 5)
    elif error == "expired_token":
        flow.update(status="expired", message="The code expired before it was authorised. Start the sign-in again.")
    elif error == "access_denied":
        flow.update(status="denied", message="The authorisation was cancelled on GitHub.")
    else:
        flow.update(status="error", message=str(result.get("error_description") or error))
    if flow["status"] != "pending":
        flow.pop("device_code", None)
    return {"status": flow["status"], "message": flow["message"], "interval": flow["interval"]}


# ── Status for the dashboard (no secrets) ───────────────────────────────────

def provider_status(project_root: Path) -> List[Dict[str, Any]]:
    copilot = copilot_config(project_root)
    copilot_error = ""
    if copilot["token"] and copilot["source"] == "dashboard":
        copilot_error = copilot_token_error(copilot["token"])
    copilot_message = (
        copilot_error
        or (f"Connected as {copilot['account']}" if copilot["account"] else "")
        or ("Token from the environment (.env)" if copilot["source"] == "env" else "")
        or ("Connected" if copilot["token"] else "Not connected. Sign in with GitHub or paste a token.")
    )
    return [
        {
            "provider": "copilot",
            "label": PROVIDER_LABELS["copilot"],
            "configured": bool(copilot["token"]),
            "ready": bool(copilot["token"]) and not copilot_error,
            "needs_login": not copilot["token"],
            "source": copilot["source"],
            "method": copilot["method"],
            "account": copilot["account"],
            "message": copilot_message,
        },
    ]


# ── Provider of each agent ──────────────────────────────────────────────────
# GitHub Copilot is the only provider: the Copilot CLI runs with the user's GitHub token.

PROVIDERS = ("copilot",)
RUNNER_DEFAULT_PROVIDER = {"copilot": "copilot"}
_COPILOT_BYOK_KEYS = (
    "COPILOT_PROVIDER_TYPE", "COPILOT_PROVIDER_BASE_URL", "COPILOT_PROVIDER_API_KEY",
    "COPILOT_PROVIDER_BEARER_TOKEN", "COPILOT_PROVIDER_WIRE_API", "COPILOT_PROVIDER_MODEL_ID",
    "COPILOT_PROVIDER_WIRE_MODEL", "COPILOT_MODEL", "COPILOT_OFFLINE",
)


def normalize_provider(value: Any) -> str:
    text = str(value or "").strip().lower()
    aliases = {"github-copilot": "copilot", "github copilot": "copilot"}
    text = aliases.get(text, text)
    return text if text in PROVIDERS else ""


def default_provider_for(runner: str) -> str:
    return RUNNER_DEFAULT_PROVIDER.get(str(runner or "").strip().lower(), "copilot")


def provider_errors(project_root: Path, provider: str) -> List[str]:
    """Why ``provider`` cannot serve agents right now (no network calls)."""
    pid = normalize_provider(provider)
    if pid == "copilot":
        config = copilot_config(project_root)
        if not config["token"]:
            return ["You are not logged in to GitHub Copilot. Connect it in Agents & Stack → AI providers."]
        if config["source"] == "dashboard":
            error = copilot_token_error(config["token"])
            if error:
                return [f"The GitHub Copilot token is not valid: {error}"]
        return []
    return [f"Unknown AI provider `{provider}`: only GitHub Copilot is available."]


def ready_providers(project_root: Path) -> List[str]:
    return [pid for pid in PROVIDERS if not provider_errors(project_root, pid)]


def provider_models(project_root: Path, provider: str, refresh: bool = False) -> Dict[str, Any]:
    pid = normalize_provider(provider)
    if pid == "copilot":
        return copilot_models(project_root, refresh=refresh)
    return {"models": [], "source": "none", "error": f"Unknown AI provider `{provider}`."}


def cached_model_ids(project_root: Path, provider: str) -> Optional[List[str]]:
    """Model ids the provider last returned (no network); None when never listed."""
    pid = normalize_provider(provider)
    models = cached_copilot_models(project_root) if pid == "copilot" else None
    return [model_id for model_id, _ in models] if models else None


def model_error(project_root: Path, provider: str, model: str, fetch_missing: bool = False) -> str:
    """Why ``model`` cannot be used with ``provider`` ("" when it can).

    ``fetch_missing`` lists the provider models once when they were never listed
    (network call: used by ``mg start``, not by the dashboard polling).
    """
    label = PROVIDER_LABELS.get(normalize_provider(provider), provider)
    if not str(model or "").strip():
        return f"no model selected for {label}. Choose one in Agents & Stack."
    ids = cached_model_ids(project_root, provider)
    if ids is None and fetch_missing:
        provider_models(project_root, provider)
        ids = cached_model_ids(project_root, provider)
    if ids is None:
        return f"the {label} model list has not been loaded yet. Open Agents & Stack and press “Refresh models”."
    if model not in ids:
        return f"model `{model}` is not offered by {label}. Choose another one in Agents & Stack."
    return ""


def runner_env(project_root: Path, runner: str, provider: str, model: str) -> Dict[str, Optional[str]]:
    """Environment overlay for one agent command (value None = remove the variable).

    Raises ``LLMSettingsError`` when the provider is not usable (not logged in).
    """
    pid = normalize_provider(provider) or default_provider_for(runner)
    errors = provider_errors(project_root, pid)
    if errors:
        raise LLMSettingsError(errors[0])
    overlay: Dict[str, Optional[str]] = {"MIGRATION_LLM_PROVIDER": pid}
    overlay.update({key: None for key in _COPILOT_BYOK_KEYS})
    overlay[COPILOT_TOKEN_ENV] = copilot_config(project_root)["token"]
    return overlay


def apply_overlay(env: Dict[str, str], overlay: Dict[str, Optional[str]]) -> None:
    for key, value in overlay.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value


def agent_selection_errors(project_root: Path, selections: Dict[str, Tuple[str, str, str]],
                           labels: Optional[Dict[str, str]] = None, fetch_missing: bool = False) -> List[str]:
    """Start blockers for ``{agent: (runner, provider, model)}``, grouped by provider."""
    labels = labels or {}
    errors: List[str] = []
    by_provider: Dict[str, List[str]] = {}
    for agent, (runner, provider, _model) in selections.items():
        pid = normalize_provider(provider) or default_provider_for(runner)
        by_provider.setdefault(pid, []).append(labels.get(agent, agent))
    for pid, agents in by_provider.items():
        for message in provider_errors(project_root, pid):
            errors.append(f"{message} (used by: {', '.join(agents)})")
    blocked = {pid for pid in by_provider if provider_errors(project_root, pid)}
    for agent, (runner, provider, model) in selections.items():
        pid = normalize_provider(provider) or default_provider_for(runner)
        if pid in blocked:
            continue
        problem = model_error(project_root, pid, model, fetch_missing=fetch_missing)
        if problem:
            errors.append(f"Agent {labels.get(agent, agent)}: {problem}")
    return errors
