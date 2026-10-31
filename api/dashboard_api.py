#!/usr/bin/env python3
"""FastAPI API server for shift88.

Exposes a pure JSON/SSE API under ``/api/*`` consumed by the dashboard
(``dashboard/index.html``) or any other client.  The dashboard HTML is served
at ``/dashboard`` (and ``/`` for convenience) — its source lives in
``dashboard/`` at the project root, fully decoupled from this module.

Security (two modes, controlled by MG_AUTH_ENABLED). In BOTH modes every
/api/* route is consumed with a JWT Bearer token; the API key is never a direct
endpoint credential, it is only exchanged for a JWT:
  - MG_AUTH_ENABLED=0 (default): login is inactive. The initial service that owns
    MG_DASHBOARD_API_KEY calls POST /api/auth/service-token once to mint a JWT,
    then authenticates every /api/* call with that Bearer token.
  - MG_AUTH_ENABLED=1: login is enabled and adds the second factor. Users obtain a
    JWT through the email OTP flow (MG_EMAIL_API_KEY / Resend delivers the code).
    Allowed users are configured via MG_ALLOWED_EMAILS (JSON array). The
    service-token exchange is disabled (403) so it cannot bypass the OTP factor.

Hardening (OWASP, feature 013): security headers + CORS (``api/security.py``,
``MG_ALLOWED_ORIGINS``), PyJWT-backed tokens, startup warning when
MG_JWT_SECRET is unset, per-user rate limits on start/codegraph-sync,
Pydantic bodies (unknown fields → 422), anti-SSRF on git URLs
(``scripts/git_url_guard.py``), single-use SSE stream tokens and WARNING logs
(``sem.auth``) for every 401.

Scope: pod-internal contract.  External exposure (ALB/ingress auth) is out of
scope.  No CLI code is imported; the engine is driven via ``migration_core``.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional

API_DIR = Path(__file__).resolve().parent
REPO_ROOT = API_DIR.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
DASHBOARD_DIR = REPO_ROOT / "dashboard"

for _path in (REPO_ROOT, API_DIR, SCRIPTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from env_config import load_project_env as _load_project_env

_environment_root = (
    REPO_ROOT if os.environ.get("SEM_IN_CONTAINER")
    else Path(os.environ.get("MG_WORKSPACE") or os.environ.get("SEM_PROJECT_ROOT") or REPO_ROOT).expanduser()
)
_load_project_env(_environment_root)


import config_store
import llm_settings
import migration_core as core
import traceability
import uvicorn
from dashboard_ui import DEFAULT_LOG_TAIL, filter_log_lines
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from git_url_guard import UnsafeGitUrlError, ensure_public_git_url
from project_setup import (
    ProjectSetupLocked,
    docs_indexed,
    project_setup_status,
    save_output_settings,
    save_project_setup,
    save_source_repo,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator
from security import add_security_middlewares, resolve_allowed_origins
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from slowapi.util import get_remote_address
from target_stack import TargetStackRegistry
from workspace_lock import WorkspaceLockError, acquire_workspace_lock

from auth.email_sender import make_email_sender
from auth.jwt_utils import AuthError, create_token, token_expires_at, verify_token
from auth.otp_store import InMemoryOTPStore

try:
    from terminal_summary import read_terminal_summary
except ImportError:  # pragma: no cover
    read_terminal_summary = None  # type: ignore[assignment]

DEFAULT_PORT = 8080
DEFAULT_POLL_SECONDS = 5
LOOPBACK_BINDS = {"127.0.0.1", "localhost", "::1"}
IN_CONTAINER = os.environ.get("SEM_IN_CONTAINER") == "1"
RUN_ID_RE = re.compile(r"[A-Za-z0-9_.-]+")
_EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$")

AUTH_LOG = logging.getLogger("sem.auth")


def _configure_logging() -> None:
    """Attach a timestamped stderr handler to the ``sem`` logger tree (once).

    uvicorn only configures its own loggers, so without this the auth
    warnings would go through Python's bare ``lastResort`` handler.
    """
    base = logging.getLogger("sem")
    if base.handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    base.addHandler(handler)
    base.setLevel(logging.INFO)


_configure_logging()

# --- CORS (MG_ALLOWED_ORIGINS, comma-separated). Unset: "*" locally, none in container ---
_allowed_origins = resolve_allowed_origins(os.environ.get("MG_ALLOWED_ORIGINS"), IN_CONTAINER)
if IN_CONTAINER and not _allowed_origins:
    warnings.warn(
        "MG_ALLOWED_ORIGINS not set in container mode — cross-origin requests are blocked "
        "(the same-origin dashboard is not affected).",
        stacklevel=1,
    )

_PLACEHOLDER_API_KEY = "change-me-before-use"
_raw_api_key = str(os.environ.get("MG_DASHBOARD_API_KEY") or "").strip()
if _raw_api_key == _PLACEHOLDER_API_KEY:
    warnings.warn(
        "MG_DASHBOARD_API_KEY is set to the default placeholder value — "
        "replace it with a strong random secret before exposing this server.",
        stacklevel=1,
    )
API_KEY = _raw_api_key or secrets.token_urlsafe(32)

# --- Auth config (MG_AUTH_ENABLED=1 activates email-OTP + JWT mode) ---
AUTH_ENABLED = os.environ.get("MG_AUTH_ENABLED", "0") == "1"
_raw_emails = str(os.environ.get("MG_ALLOWED_EMAILS") or "[]").strip()
try:
    _parsed_emails = json.loads(_raw_emails)
    ALLOWED_EMAILS: set[str] = {str(e).lower().strip() for e in _parsed_emails if e}
except (json.JSONDecodeError, TypeError):
    ALLOWED_EMAILS = set()
JWT_SECRET = str(os.environ.get("MG_JWT_SECRET") or "").strip() or secrets.token_hex(32)


def _warn_if_ephemeral_jwt_secret() -> None:
    """Warn at startup when MG_JWT_SECRET is absent and a random secret is in use."""
    if not str(os.environ.get("MG_JWT_SECRET") or "").strip():
        warnings.warn(
            "MG_JWT_SECRET not set — random secret in use. All sessions invalidated on restart.",
            stacklevel=1,
        )


def _warn_if_auth_disabled_remote() -> None:
    """Warn when AUTH is disabled but the server appears to be reachable remotely.

    In AUTH=0 mode the API key is injected into the dashboard HTML, so anyone
    who can reach the HTTP endpoint can read it.  This is safe for loopback-only
    use but dangerous when the server binds 0.0.0.0 (container mode) without
    enabling the email-OTP auth layer.
    """
    if AUTH_ENABLED:
        return
    bind = str(os.environ.get("MG_DASHBOARD_BIND") or "").strip()
    is_remote_bind = bind and bind not in LOOPBACK_BINDS
    if IN_CONTAINER or is_remote_bind:
        warnings.warn(
            "MG_AUTH_ENABLED=0 but the server is running in container/remote mode. "
            "The API key is embedded in the dashboard HTML and accessible to anyone "
            "who can reach this endpoint. Set MG_AUTH_ENABLED=1 for remote deployments.",
            stacklevel=1,
        )


_warn_if_ephemeral_jwt_secret()
_warn_if_auth_disabled_remote()
OTP_EXPIRES_MIN = int(os.environ.get("MG_OTP_EXPIRES_MIN") or "15")
OTP_COOLDOWN_SEC = int(os.environ.get("MG_OTP_COOLDOWN_SEC") or "90")
OTP_MAX_ATTEMPTS = int(os.environ.get("MG_OTP_MAX_ATTEMPTS") or "5")

OTP_STORE = InMemoryOTPStore()
_email_sender = make_email_sender(
    provider=os.environ.get("MG_EMAIL_PROVIDER", "smtp"),
    api_key=os.environ.get("MG_EMAIL_API_KEY", ""),
    from_addr=os.environ.get("MG_EMAIL_FROM", ""),
    smtp_host=os.environ.get("MG_SMTP_HOST", ""),
    smtp_port=int(os.environ.get("MG_SMTP_PORT") or "587"),
    smtp_user=os.environ.get("MG_SMTP_USER", ""),
    smtp_password=os.environ.get("MG_SMTP_PASSWORD", ""),
    smtp_tls=os.environ.get("MG_SMTP_TLS", "1") == "1",
)

# If SEM_RUNTIME_CONFIG points to a non-existent file (e.g. /config/runtime.yaml not
# volume-mounted in dev), fall back silently to the bundled orchestration/runtime.config.yaml.
_rc_configured = os.environ.get("SEM_RUNTIME_CONFIG", "").strip()
if _rc_configured and not Path(_rc_configured).expanduser().exists():
    _bundled_rc = Path(__file__).resolve().parents[1] / "orchestration" / "runtime.config.yaml"
    if _bundled_rc.exists():
        os.environ["SEM_RUNTIME_CONFIG"] = str(_bundled_rc)
    else:
        os.environ.pop("SEM_RUNTIME_CONFIG", None)


def _env_default(name: str, fallback: str) -> str:
    return str(os.environ.get(name) or "").strip() or fallback


def _mode() -> str:
    return "server" if IN_CONTAINER else "local"


def project_root() -> Path:
    # Inside the container SEM_PROJECT_ROOT is authoritative (/app).
    # MG_WORKSPACE is a host-side variable; if it leaks into the container via
    # env_file it must be ignored so the volume mount at /app is used correctly.
    if IN_CONTAINER:
        return Path(_env_default("SEM_PROJECT_ROOT", ".")).expanduser().resolve()
    return Path(
        _env_default("MG_WORKSPACE", _env_default("SEM_WORKSPACE_ROOT", _env_default("SEM_PROJECT_ROOT", ".")))
    ).expanduser().resolve()


def _engine() -> core.HeadlessMigrator:
    return core.HeadlessMigrator(project_root())


def _dashboard_html_path(page: str = "index") -> Path:
    dist = DASHBOARD_DIR / "dist" / f"{page}.html"
    src = DASHBOARD_DIR / f"{page}.html"
    return dist if dist.exists() else src


def _read_dashboard_html(page: str = "index") -> str:
    index = _dashboard_html_path(page)
    if not index.exists():
        raise FileNotFoundError(f"dashboard/{page}.html not found at {index}")
    return index.read_text(encoding="utf-8")


class RunManager:
    """Owns the single in-process migration run and a small action history."""

    def __init__(self) -> None:
        self._thread: Optional[threading.Thread] = None
        self._active: Optional[core.MigrationCore] = None
        self._lock = threading.Lock()
        self.actions: List[Dict[str, Any]] = []
        self._auto = False

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def is_auto(self) -> bool:
        return self._auto and self.is_running()

    def record(self, payload: Dict[str, Any]) -> None:
        entry = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **payload}
        self.actions.append(entry)
        self.actions = self.actions[-30:]

    def start(self, module: str, submodule: str) -> Dict[str, Any]:
        with self._lock:
            if self.is_running():
                result = {"ok": False, "returncode": 3, "error": "A run is already active in this process."}
                self.record({"action": "start", **result})
                return result

            engine = core.MigrationCore(project_root())
            self._active = engine

            def _target() -> None:
                try:
                    engine.start(module, submodule)
                except Exception as exc:  # noqa: BLE001
                    self.record({"action": "run-error", "ok": False, "error": str(exc)})
                finally:
                    self._active = None

            self._thread = threading.Thread(target=_target, name="migration-run", daemon=True)
            self._thread.start()
            result = {"ok": True, "returncode": 0, "queued": True}
            self.record({"action": "start", **result})
            return result

    def run_decision(self, decision: str, module: str = "", submodule: str = "") -> Dict[str, Any]:
        """Dispatch a progression decision using the shared core logic.

        All decision semantics (next/auto/ask/stop/select) live in
        ``HeadlessMigrator.decide_progression`` / ``run_progression`` so the
        dashboard, API and CLI behave identically. This only owns the
        background thread and single-run guard.
        """
        decision = (decision or "").strip().lower()
        engine = core.MigrationCore(project_root())
        plan = engine.decide_progression(decision, module, submodule)
        if not plan.get("ok") or not plan.get("will_run"):
            self.record({"action": "progression", "decision": decision, **plan})
            return {**plan, "queued": False}
        with self._lock:
            if self.is_running():
                result = {"ok": False, "error": "A run is already active in this process.", "action": decision}
                self.record({"action": "progression", **result})
                return result
            self._active = engine
            self._auto = bool(plan.get("loop"))

            def _target() -> None:
                try:
                    engine.run_progression(decision, module, submodule)
                except Exception as exc:  # noqa: BLE001
                    self.record({"action": "progression-error", "ok": False, "error": str(exc)})
                finally:
                    self._active = None
                    self._auto = False

            self._thread = threading.Thread(target=_target, name="migration-progression", daemon=True)
            self._thread.start()
        result = {"ok": True, "queued": True, "action": plan.get("action"),
                  "target": plan.get("target"), "loop": bool(plan.get("loop"))}
        self.record({"action": "progression", "decision": decision, **result})
        return result

    def stop(self) -> Dict[str, Any]:
        active = self._active
        try:
            if active is not None:
                active.request_stop()
                result = {"ok": True, "returncode": 0}
            else:
                rc = _engine().stop()
                result = {"ok": rc == 0, "returncode": rc}
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "returncode": 1, "error": str(exc)}
        self.record({"action": "stop", **result})
        return result


RUNS = RunManager()
SHUTTING_DOWN = threading.Event()
STARTUP_ORDERING_ACTIVE = threading.Event()


def _preflight_operation_blocker() -> str:
    preflight = globals().get("PREFLIGHT")
    if preflight is not None and preflight.is_running():
        status = preflight.op_status()
        label = str(status.get("label") or status.get("operation") or "Setup validation").strip()
        return f"{label} in progress"
    if STARTUP_ORDERING_ACTIVE.is_set():
        return "Ordering modules in progress"
    return ""


def _docs_ready() -> bool:
    # True only if the intake index has been built — mere file presence in input/
    # is not enough, the intake must have been executed (and will be cleared by clean).
    return docs_indexed(project_root())


def _project_setup_status() -> Dict[str, Any]:
    """Project setup + Setup/Start gating, resolved by the core (project_setup)."""
    root = project_root()
    try:
        generated = _engine().paths.generated_root
    except Exception:  # noqa: BLE001
        generated = None
    status = project_setup_status(root, generated)
    operation = PREFLIGHT.op_status()
    if operation.get("operation") == "run-intake" and operation.get("status") == "error":
        status["missing"] = list(status.get("missing") or []) + [
            "Documentation validation/ordering failed: " + str(operation.get("error") or "retry validation in Setup")
        ]
        status["start_allowed"] = False
    if not any(module.get("submodules") for module in _engine().modules_data()):
        status["missing"] = list(status.get("missing") or []) + [
            "No modules/submodules available: restore input/documentation and validate documentation in Setup."
        ]
        status["start_allowed"] = False
    try:
        ai_errors = _engine().ai_start_errors(fetch_missing=False)
    except Exception as exc:  # noqa: BLE001
        ai_errors = [f"AI runtime could not be checked: {exc}"]
    status["ai_errors"] = ai_errors
    if ai_errors:
        status["missing"] = list(status.get("missing") or []) + [e for e in ai_errors if e not in (status.get("missing") or [])]
        status["start_allowed"] = False
    blocker = _preflight_operation_blocker()
    if blocker:
        missing = list(status.get("missing") or [])
        if blocker not in missing:
            missing.append(blocker)
        status["missing"] = missing
        status["start_allowed"] = False
        status["preflight_running"] = True
        status["preflight_blocker"] = blocker
    else:
        status["preflight_running"] = False
        status["preflight_blocker"] = ""
    return status


def _start_blocked_reason() -> str:
    """Return why Start is not allowed yet ('' when allowed). Setup must run first."""
    try:
        status = _project_setup_status()
    except ValueError as exc:
        return str(exc)
    if status.get("start_allowed"):
        return ""
    ai_errors = list(status.get("ai_errors") or [])
    others = [item for item in status.get("missing") or [] if item not in ai_errors]
    if ai_errors and not others:
        return "Cannot start: " + " ".join(ai_errors)
    return "Run Setup first: " + "; ".join(status.get("missing") or [])


def _maybe_run_startup_ordering() -> None:
    """Run LLM module ordering on startup when documentation exists but no
    mandatory (model-driven) order has been produced yet.

    Default behaviour: when the container (re)starts, the ordering is executed
    by the configured runner/model (GitHub Copilot) instead of falling back to
    the deterministic order. Non-blocking and best-effort; once migration-order.json
    is written with ``mandatory: true`` this becomes a no-op.
    """
    if os.environ.get("SEM_AUTO_ORDER_ON_STARTUP", "1") == "0":
        return
    try:
        root = project_root()
        docs_dir = root / "input" / "documentation"
        if not docs_dir.is_dir() or not any(p.is_dir() and not p.name.startswith(".") for p in docs_dir.iterdir()):
            return
        from module_order import load_order_plan
        plan = load_order_plan(root)
        if plan and plan.get("mandatory") is True:
            return
        engine = _engine()
        threading.Thread(
            target=_run_startup_ordering,
            args=(root, engine),
            name="startup-ordering",
            daemon=True,
        ).start()
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("sem").warning("startup ordering skipped: %s", exc)


def _run_startup_ordering(root: Path, engine: Any) -> None:
    STARTUP_ORDERING_ACTIVE.set()
    try:
        from module_order import run_ordering
        with acquire_workspace_lock(engine.paths.pre_migration_root, "startup-ordering"):
            result = run_ordering(
                project_root=root,
                runner_overrides=engine.agent_runners_get(),
                model_overrides=engine.agent_models_get(),
            )
        if result is not None and getattr(result, "success", False):
            RUNS.record({"action": "startup-ordering", "ok": True})
        else:
            errors = result.errors if result is not None else ["module_order unavailable"]
            RUNS.record({"action": "startup-ordering", "ok": False, "error": "; ".join(errors)})
    except Exception as exc:  # noqa: BLE001
        RUNS.record({"action": "startup-ordering", "ok": False, "error": str(exc)})
    finally:
        STARTUP_ORDERING_ACTIVE.clear()


async def _lifespan(_app: FastAPI):
    try:
        config_store.ensure_imported(project_root())
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("config store import failed")
    try:
        import stack_builder

        stack_builder.sync_stacks(project_root(), logging.getLogger(__name__).info)
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("stack catalog sync failed")
    _maybe_run_startup_ordering()
    yield
    SHUTTING_DOWN.set()
    OTP_STORE.stop()


_swagger_enabled = os.getenv("MG_SWAGGER", "0") == "1"
app = FastAPI(
    title="shift88 API",
    docs_url="/docs" if _swagger_enabled else None,
    redoc_url="/redoc" if _swagger_enabled else None,
    openapi_url="/openapi.json" if _swagger_enabled else None,
    lifespan=_lifespan,
)

from stack_builder_security import SecurityError as StackSecurityError  # noqa: E402
from stack_builder_security import StackBuilderFirewall

app.add_middleware(StackBuilderFirewall)


@app.exception_handler(StackSecurityError)
async def stack_security_error(_request: Request, exc: StackSecurityError) -> JSONResponse:
    logging.getLogger(__name__).warning("Create Skill rejected input: %s", exc.code)
    return _no_store({"ok": False, "error": str(exc), "code": exc.code}, status_code=400)


_assets_dir = DASHBOARD_DIR / "dist" / "assets"
if _assets_dir.is_dir():
    app.mount("/assets", StaticFiles(directory=str(_assets_dir)), name="dashboard-assets")

# Paths that are always public — health probes and the auth flow itself.
# The dashboard HTML (/ and /dashboard) is also public: it serves the login
# form when AUTH_ENABLED=1; the JS hides dashboard content until authenticated.
_PUBLIC_PATHS: frozenset[str] = frozenset({
    "/", "/dashboard", "/dashboard2",
    "/health", "/healthz", "/ready", "/readyz",
    "/api/auth/request-code", "/api/auth/verify-code", "/api/auth/service-token",
})
# Routes that authenticate themselves (Bearer JWT or single-use stream token)
# and therefore bypass the gate: EventSource cannot send an Authorization header.
_SELF_AUTHENTICATED_PATHS: frozenset[str] = frozenset({"/api/logs/stream"})


def _bearer_token(request: Request) -> str:
    auth_header = request.headers.get("Authorization", "")
    return auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""


def _log_safe(value: Any, limit: int = 200) -> str:
    """Neutralise CR/LF and other control chars before writing to logs (log injection)."""
    text = "".join(ch if ch.isprintable() else "?" for ch in str(value or ""))
    return text[:limit] or "-"


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else ""


def _log_auth_failure(request: Request, reason: str) -> None:
    AUTH_LOG.warning(
        "401 path=%s ip=%s reason=%s",
        _log_safe(request.url.path), _log_safe(_client_ip(request)), _log_safe(reason),
    )


@app.middleware("http")
async def _auth_gate(request: Request, call_next):
    """Block every route except _PUBLIC_PATHS when AUTH_ENABLED=1 and no valid session."""
    path = request.url.path
    if (not AUTH_ENABLED or path in _PUBLIC_PATHS or path in _SELF_AUTHENTICATED_PATHS
            or path.startswith("/assets/")):
        return await call_next(request)
    token = _bearer_token(request)
    reason = "missing token"
    if token:
        try:
            verify_token(token, JWT_SECRET)
        except AuthError as exc:
            reason = str(exc)
        else:
            return await call_next(request)
    _log_auth_failure(request, reason)
    return JSONResponse({"detail": "not authenticated"}, status_code=401,
                        headers={"Cache-Control": "no-store"})


async def require_auth(request: Request) -> None:
    # JWT Bearer is required on every /api/* route in both modes. The API key is
    # never a direct credential here; it is only exchanged for a JWT (AUTH=0) via
    # /api/auth/service-token, or issued by the OTP login flow (AUTH=1).
    token = _bearer_token(request)
    if not token:
        _log_auth_failure(request, "missing authorization header")
        raise HTTPException(status_code=401, detail="missing authorization header")
    try:
        verify_token(token, JWT_SECRET)
    except AuthError as exc:
        _log_auth_failure(request, str(exc))
        raise HTTPException(status_code=401, detail=str(exc)) from exc


def _no_store(payload: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status_code, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------------------
# Rate limiting (slowapi) — only on long-running / destructive endpoints
# ---------------------------------------------------------------------------

def _rate_limit_key(request: Request) -> str:
    """Bucket per authenticated user (JWT ``sub``); fall back to the peer IP.

    Keying by IP alone would put every user behind the ALB into one bucket.
    Limited routes run after ``require_auth``, so the fallback is rarely used.
    """
    token = _bearer_token(request)
    if token:
        try:
            sub = str(verify_token(token, JWT_SECRET).get("sub") or "")
        except AuthError:
            sub = ""
        if sub:
            return f"sub:{sub}"
    return f"ip:{get_remote_address(request)}"


_limiter = Limiter(key_func=_rate_limit_key)
app.state.limiter = _limiter


def _retry_after_seconds(request: Request) -> int:
    current = getattr(request.state, "view_rate_limit", None)
    if not current:
        return 0
    try:
        reset_at, _remaining = _limiter.limiter.get_window_stats(current[0], *current[1])
    except Exception:  # noqa: BLE001
        return 0
    return max(1, int(reset_at - time.time()) + 1)


async def _rate_limit_exceeded(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    headers = {"Cache-Control": "no-store"}
    retry_after = _retry_after_seconds(request)
    if retry_after:
        headers["Retry-After"] = str(retry_after)
    return JSONResponse(
        {"ok": False, "error": "rate_limited", "detail": f"Rate limit exceeded: {exc.detail}"},
        status_code=429, headers=headers,
    )


app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded)

# Middleware order (Starlette wraps the last-added outermost):
#   SecurityHeaders -> CORS -> SlowAPI -> _auth_gate -> routes
# so 401s from the gate, 429s and CORS preflights also carry security headers.
# Note: SlowAPIASGIMiddleware re-sends http.response.start on every body chunk
# (breaks multi-chunk/SSE responses), so the BaseHTTPMiddleware variant is used.
app.add_middleware(SlowAPIMiddleware)
add_security_middlewares(app, _allowed_origins)


def _spawn_background(name: str, target: Callable[[], None]) -> None:
    threading.Thread(target=target, name=name, daemon=True).start()


# ---------------------------------------------------------------------------
# Auth endpoints (/api/auth/*) — no JWT required
# ---------------------------------------------------------------------------

class _RequestCodeBody(BaseModel):
    email: str

    @field_validator("email")
    @classmethod
    def _validate_email(cls, v: str) -> str:
        v = v.strip().lower()
        if not _EMAIL_RE.match(v):
            raise ValueError("invalid email address")
        return v


class _VerifyCodeBody(BaseModel):
    email: str
    code: str
    session_hours: int = 10

    @field_validator("session_hours")
    @classmethod
    def _validate_session_hours(cls, v: int) -> int:
        return max(1, min(v, 10))

    @field_validator("email")
    @classmethod
    def _validate_email(cls, v: str) -> str:
        return v.strip().lower()

    @field_validator("code")
    @classmethod
    def _validate_code(cls, v: str) -> str:
        v = v.strip()
        if not v.isdigit() or len(v) != 6:
            raise ValueError("code must be exactly 6 digits")
        return v


def _write_access_event(event: str, email: str, status: str) -> None:
    try:
        root = project_root()
        events_dir = root / "output" / "access-events"
        events_dir.mkdir(parents=True, exist_ok=True)
        email_hash = "sha256:" + hashlib.sha256(email.lower().strip().encode()).hexdigest()
        email_domain = email.split("@")[-1] if "@" in email else ""
        entry = json.dumps({
            "event": event,
            "email_hash": email_hash,
            "email_domain": email_domain,
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "status": status,
        })
        with open(events_dir / "access-events.jsonl", "a", encoding="utf-8") as fh:
            fh.write(entry + "\n")
    except Exception:
        pass


@app.post("/api/auth/request-code")
async def api_auth_request_code(body: _RequestCodeBody) -> JSONResponse:
    email = body.email
    if AUTH_ENABLED and email not in ALLOWED_EMAILS:
        return _no_store({"error": "email_not_allowed"}, status_code=403)

    entry = OTP_STORE.get(email)
    now = time.time()
    if entry and (now - entry.last_resend_at) < OTP_COOLDOWN_SEC and entry.last_resend_at > 0:
        retry_after = int(OTP_COOLDOWN_SEC - (now - entry.last_resend_at)) + 1
        return _no_store({"error": "rate_limited", "retry_after": retry_after}, status_code=429)

    code = str(secrets.randbelow(1_000_000)).zfill(6)
    code_hash = hashlib.sha256(code.encode()).hexdigest()
    expires_at = now + OTP_EXPIRES_MIN * 60

    OTP_STORE.store(email, code_hash, expires_at)
    OTP_STORE.update_resend(email)

    try:
        await _email_sender.send_otp(email, code, OTP_EXPIRES_MIN)
        _write_access_event("dashboard_access_code_requested", email, "sent")
    except Exception as exc:
        _write_access_event("dashboard_access_code_requested", email, "failed")
        return _no_store({"error": "email_send_failed", "detail": str(exc)[:120]}, status_code=500)

    return _no_store({
        "status": "sent",
        "expires_in_seconds": OTP_EXPIRES_MIN * 60,
        "cooldown_seconds": OTP_COOLDOWN_SEC,
    })


@app.post("/api/auth/verify-code")
async def api_auth_verify_code(body: _VerifyCodeBody) -> JSONResponse:
    email = body.email
    code = body.code

    entry = OTP_STORE.get(email)
    if entry is None:
        return _no_store({"error": "no_pending_code"}, status_code=404)

    if entry.expires_at < time.time():
        OTP_STORE.delete(email)
        _write_access_event("dashboard_access_verified", email, "expired_code")
        return _no_store({"error": "expired_code"}, status_code=401)

    attempts = OTP_STORE.increment_attempts(email)
    if attempts > OTP_MAX_ATTEMPTS:
        OTP_STORE.delete(email)
        _write_access_event("dashboard_access_verified", email, "too_many_attempts")
        return _no_store({"error": "too_many_attempts"}, status_code=429)

    code_hash = hashlib.sha256(code.encode()).hexdigest()
    if not secrets.compare_digest(code_hash, entry.code_hash):
        _write_access_event("dashboard_access_verified", email, "invalid_code")
        return _no_store({"error": "invalid_code"}, status_code=401)

    OTP_STORE.delete(email)
    token = create_token(email, JWT_SECRET, expires_hours=body.session_hours)
    expires_epoch = token_expires_at(token)
    _write_access_event("dashboard_access_verified", email, "verified")

    return _no_store({
        "token": token,
        "expires_in": body.session_hours * 3600,
        "expires_at_epoch": expires_epoch,
        "email": email,
    })


@app.post("/api/auth/service-token")
async def api_auth_service_token(request: Request) -> JSONResponse:
    """Exchange the static dashboard API key for a JWT (AUTH_ENABLED=0 only).

    In auth-disabled mode there is no login flow; the initial service that owns
    MG_DASHBOARD_API_KEY calls this once to obtain a short-lived JWT, then
    authenticates every /api/* call with that Bearer token — identical to auth
    mode. Disabled (403) when AUTH_ENABLED=1 so it cannot bypass the OTP factor.
    """
    if AUTH_ENABLED:
        return _no_store({"error": "login_required"}, status_code=403)
    x_api_key = (request.headers.get("X-API-Key") or "").strip()
    if not x_api_key or not secrets.compare_digest(x_api_key, API_KEY):
        _log_auth_failure(request, "invalid api key")
        return _no_store({"error": "invalid_api_key"}, status_code=401)
    token = create_token("service@local", JWT_SECRET, expires_hours=10)
    return _no_store({
        "token": token,
        "expires_in": 10 * 3600,
        "expires_at_epoch": token_expires_at(token),
        "email": "service@local",
    })


@app.get("/api/auth/me", dependencies=[Depends(require_auth)])
async def api_auth_me(request: Request) -> JSONResponse:
    token = _bearer_token(request)
    exp = token_expires_at(token)
    email = ""
    if token:
        try:
            payload = verify_token(token, JWT_SECRET)
            email = str(payload.get("sub") or "")
        except AuthError:
            pass
    expires_iso = datetime.fromtimestamp(exp, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if exp else ""
    return _no_store({"email": email, "token_expires_at": expires_iso})


# Single-use, short-lived tokens for the SSE log stream (EventSource cannot send
# headers, so the long-lived session JWT must never travel in the query string).
SSE_TOKEN_TTL_SECONDS = 30
_SSE_TOKENS_MAX = 1024
_SSE_TOKENS: dict[str, float] = {}
_SSE_TOKENS_LOCK = threading.Lock()


def _issue_sse_token() -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _SSE_TOKENS_LOCK:
        for key in [k for k, exp in _SSE_TOKENS.items() if exp <= now]:
            del _SSE_TOKENS[key]
        while len(_SSE_TOKENS) >= _SSE_TOKENS_MAX:
            _SSE_TOKENS.pop(next(iter(_SSE_TOKENS)))  # evict oldest
        _SSE_TOKENS[token] = now + SSE_TOKEN_TTL_SECONDS
    return token


def _consume_sse_token(token: str) -> bool:
    with _SSE_TOKENS_LOCK:
        exp = _SSE_TOKENS.pop(token, None)
    return exp is not None and exp > time.time()


@app.post("/api/auth/stream-token", dependencies=[Depends(require_auth)])
async def api_auth_stream_token() -> JSONResponse:
    """Issue a single-use token (30 s) to open ``GET /api/logs/stream?token=``."""
    return _no_store({"token": _issue_sse_token(), "expires_in": SSE_TOKEN_TTL_SECONDS})


# ---------------------------------------------------------------------------
# Health / readiness
# ---------------------------------------------------------------------------

@app.get("/health")
@app.get("/healthz")
def health() -> JSONResponse:
    if SHUTTING_DOWN.is_set():
        return _no_store({"status": "shutting_down"}, status_code=503)
    return _no_store({"status": "ok"})


@app.get("/ready")
@app.get("/readyz")
def ready() -> JSONResponse:
    if SHUTTING_DOWN.is_set():
        return _no_store({"ready": False, "reason": "shutting_down"}, status_code=503)
    ok, reason = _readiness()
    return _no_store({"ready": ok, "reason": reason}, status_code=200 if ok else 503)


def _readiness() -> tuple[bool, str]:
    root = project_root()
    if not root.is_dir():
        return False, f"workspace missing: {root}"
    if not os.access(root, os.W_OK):
        return False, f"workspace not writable: {root}"
    try:
        _engine()
    except Exception as exc:  # noqa: BLE001
        return False, f"engine unavailable: {exc}"
    return True, "ok"


# ---------------------------------------------------------------------------
# Dashboard UI (serves dashboard/index.html with API key injected)
# ---------------------------------------------------------------------------

def _serve_dashboard(page: str = "index") -> HTMLResponse:
    try:
        body = (
            _read_dashboard_html(page)
            .replace("__DASHBOARD_API_KEY__", "" if AUTH_ENABLED else API_KEY)
            .replace("'__AUTH_ENABLED__'", f"'{'1' if AUTH_ENABLED else '0'}'")
            .replace("'__AUTH_COOLDOWN_SEC__'", f"'{OTP_COOLDOWN_SEC}'")
        )
    except FileNotFoundError as exc:
        body = f"<pre>Dashboard not found: {exc}\nPlease ensure dashboard/{page}.html exists.</pre>"
    return HTMLResponse(body, headers={"Cache-Control": "no-store"})


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return _serve_dashboard()


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard() -> HTMLResponse:
    return _serve_dashboard()


@app.get("/dashboard2", response_class=HTMLResponse)
def dashboard2() -> HTMLResponse:
    """shift88 — Dashboard V2 (independent from the V1 UI)."""
    return _serve_dashboard("dashboard2")


# ---------------------------------------------------------------------------
# Read endpoints
# ---------------------------------------------------------------------------

def _config_block() -> Dict[str, Any]:
    return {
        "mode": _mode(),
        "target": "local",
        "workspace": str(project_root()),
        "poll_seconds": DEFAULT_POLL_SECONDS,
    }


def _state_payload(run_id: str = "") -> Dict[str, Any]:
    started = time.monotonic()
    data = _engine().state_data(run_id)
    return {"remote": {"ok": True, "elapsed_seconds": round(time.monotonic() - started, 3), "mode": _mode()}, "data": data}


def _modules_items() -> List[Dict[str, Any]]:
    return _engine().modules_data()


LOG_KINDS = ("migration", "analysis", "stack-builder")


def _kind_log_lines(kind: str, tail: int, run_id: str = "") -> List[str]:
    """Raw log lines of the latest (or given) run of one execution kind."""
    if kind in ("", "migration"):
        return _engine().logs_lines(run_id=run_id, tail=tail)
    import code_analysis
    import stack_builder

    module = {"analysis": code_analysis, "stack-builder": stack_builder}.get(kind)
    if module is None:
        raise HTTPException(status_code=400, detail=f"Unknown log kind '{kind}'. Expected one of {list(LOG_KINDS)}.")
    return module.logs_lines(project_root(), run_id=run_id, tail=tail)


def _logs_payload(tail: int = DEFAULT_LOG_TAIL, kind: str = "migration", run_id: str = "") -> Dict[str, Any]:
    tail = max(20, min(1000, tail))
    lines = _kind_log_lines(kind, tail, run_id)
    return {"remote": {"ok": True, "mode": _mode()}, "kind": kind or "migration", "lines": filter_log_lines(lines)[-tail:]}


def _usage_payload() -> Dict[str, Any]:
    return {"remote": {"ok": True, "mode": _mode()}, "data": _engine().spend_data()}


# Workspace epoch: a marker file at the root of output/. Every clean mode
# (mg clean --generated-only / --output-only / --full) wipes output/,
# deleting the marker. The next overview recreates it with a new id;
# the browser sees the id change and
# reloads the page (like F5) so no stale data (costs, progress...) survives.
WORKSPACE_EPOCH_FILE = ".dashboard-epoch"
_EPOCH_LOCK = threading.Lock()


def _workspace_epoch() -> Optional[str]:
    """Return the current workspace epoch id, creating it if missing.

    Returns None when output/ is not writable so the dashboard never enters a
    reload loop because of a marker it cannot persist.
    """
    try:
        marker = _engine().paths.output_root / WORKSPACE_EPOCH_FILE
    except Exception:  # noqa: BLE001
        return None
    with _EPOCH_LOCK:
        try:
            value = marker.read_text(encoding="utf-8").strip()
            if value:
                return value
        except OSError:
            pass
        value = uuid.uuid4().hex
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(value, encoding="utf-8")
        except OSError:
            return None
        return value


@app.get("/api/state", dependencies=[Depends(require_auth)])
def api_state() -> JSONResponse:
    return _no_store(_state_payload())


@app.get("/api/modules", dependencies=[Depends(require_auth)])
def api_modules() -> JSONResponse:
    try:
        return _no_store({"remote": {"ok": True, "mode": _mode()}, "items": _modules_items()})
    except Exception:
        return _no_store({"remote": {"ok": False, "mode": _mode()}, "items": []})


@app.get("/api/logs", dependencies=[Depends(require_auth)])
def api_logs(tail: int = DEFAULT_LOG_TAIL, kind: str = "migration", run_id: str = "") -> JSONResponse:
    return _no_store(_logs_payload(tail=tail, kind=kind, run_id=run_id))


@app.get("/api/logs/kinds", dependencies=[Depends(require_auth)])
def api_logs_kinds() -> JSONResponse:
    """Execution kinds whose logs can be shown, with the latest run of each."""
    import code_analysis
    import stack_builder

    root = project_root()
    migration = _engine()._read_json(_engine().current_state_path) or {}  # noqa: SLF001
    latest = {
        "migration": {"run_id": str(migration.get("run_id") or ""), "status": str(migration.get("status") or "")},
        "analysis": (code_analysis.list_runs(root) or [{}])[0],
        "stack-builder": (stack_builder.list_runs(root) or [{}])[0],
    }
    labels = {"migration": "Migration", "analysis": "Code analysis", "stack-builder": "Stack builder"}
    return _no_store({"kinds": [{"id": k, "label": labels[k], "latest": latest[k]} for k in LOG_KINDS]})


@app.get("/api/artifacts", dependencies=[Depends(require_auth)])
def api_artifacts(limit: int = 120) -> JSONResponse:
    generated = _engine().paths.generated_root
    items: List[str] = []
    if generated.exists():
        items = sorted(str(p) for p in generated.rglob("*") if p.is_file())
    return _no_store({"remote": {"ok": True, "mode": _mode()}, "items": items[-limit:]})


@app.get("/api/doctor", dependencies=[Depends(require_auth)])
def api_doctor() -> JSONResponse:
    buf = io.StringIO()
    engine = _engine()
    try:
        with contextlib.redirect_stdout(buf):
            rc = engine.show_config()
    except Exception as exc:  # noqa: BLE001
        return _no_store({"ok": False, "returncode": 1, "stdout": buf.getvalue(), "stderr": str(exc)})
    return _no_store({"ok": rc == 0, "returncode": rc, "stdout": buf.getvalue(), "stderr": ""})


@app.get("/api/run-summary", dependencies=[Depends(require_auth)])
def api_run_summary(run_id: str = "") -> JSONResponse:
    resolved = run_id.strip() or str(_engine().state_data().get("run_id") or "").strip()
    if not resolved or not RUN_ID_RE.fullmatch(resolved) or read_terminal_summary is None:
        return _no_store({"available": False})
    data = read_terminal_summary(project_root(), resolved)
    if not data or str(data.get("run_id") or "") != resolved:
        return _no_store({"available": False})
    return _no_store({"available": True, **data})


@app.get("/api/traceability", dependencies=[Depends(require_auth)])
def api_traceability() -> JSONResponse:
    engine = _engine()
    try:
        current = traceability.build_snapshot(engine)
    except Exception as exc:  # noqa: BLE001
        current = {"error": str(exc), "modules": [], "runs": [], "steps": [], "totals": {}}
    return _no_store({"current": current, "archives": traceability.list_archives(engine.paths.output_root)})


@app.get("/api/traceability/archive", dependencies=[Depends(require_auth)])
def api_traceability_archive(archive_id: str) -> JSONResponse:
    data = traceability.read_archive(_engine().paths.output_root, archive_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Archive not found")
    return _no_store(data)


@app.get("/api/traceability/log", dependencies=[Depends(require_auth)])
def api_traceability_log(module: str, submodule: str, archive_id: str = "", tail: int = 400) -> JSONResponse:
    paths = _engine().paths
    lines = traceability.read_submodule_log(
        paths.output_root, module, submodule, archive_id=archive_id, tail=tail,
    )
    if lines is None:
        raise HTTPException(status_code=404, detail="Log not found")
    return _no_store({"lines": lines})


@app.get("/api/overview", dependencies=[Depends(require_auth)])
def api_overview() -> JSONResponse:
    epoch = _workspace_epoch()
    try:
        state = _state_payload()
        modules = _modules_items()
        submodule_count = sum(len(m.get("submodules") or []) for m in modules)
        usage = _usage_payload()
        logs = _logs_payload(tail=80)
    except Exception as exc:  # noqa: BLE001
        return _no_store({
            "config": _config_block(),
            "workspace_ok": False,
            "workspace_epoch": epoch,
            "docs_ready": _docs_ready(),
            "error": str(exc),
            "state": {"remote": {"ok": False, "mode": _mode()}, "data": {"status": "not_started"}},
            "logs": {"remote": {"ok": False, "mode": _mode()}, "lines": []},
            "usage": {"remote": {"ok": False, "mode": _mode()}, "data": {}},
            "modules": {"count": 0, "submodule_count": 0},
            "actions": list(RUNS.actions),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })
    try:
        completion = _engine().completion_data()
    except Exception:
        completion = {
            "ever_started": False, "completed": 0, "pending": 0, "total": 0,
            "not_applicable": 0, "percentage": 0, "steps_completed": 0, "steps_total": 0,
        }
    try:
        setup_status: Optional[Dict[str, Any]] = _project_setup_status()
    except ValueError:
        setup_status = None
    return _no_store({
        "config": _config_block(),
        "workspace_ok": True,
        "workspace_epoch": epoch,
        "docs_ready": _docs_ready(),
        "project_setup": setup_status,
        "state": state,
        "logs": logs,
        "usage": usage,
        "modules": {"count": len(modules), "submodule_count": submodule_count, "completion": completion},
        "actions": list(RUNS.actions),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })


# ---------------------------------------------------------------------------
# SSE log stream
# ---------------------------------------------------------------------------

@app.get("/api/logs/stream")
async def api_logs_stream(request: Request, token: str = "", kind: str = "migration") -> StreamingResponse:
    """Server-Sent Events endpoint for real-time log tailing.

    Auth (checked once, when the stream opens):
      - ``Authorization: Bearer <JWT>`` → verified as a session JWT (backward compatible).
      - ``?token=<stream token>`` → single-use 30 s token from
        ``POST /api/auth/stream-token`` (EventSource cannot set headers).
      - neither → 401.
    """
    if request.headers.get("Authorization", "").startswith("Bearer "):
        try:
            verify_token(_bearer_token(request), JWT_SECRET)
        except AuthError as exc:
            _log_auth_failure(request, str(exc))
            raise HTTPException(status_code=401, detail=str(exc)) from exc
    elif token.strip():
        if not _consume_sse_token(token.strip()):
            _log_auth_failure(request, "invalid or expired stream token")
            raise HTTPException(status_code=401, detail="invalid or expired stream token")
    else:
        _log_auth_failure(request, "missing authorization")
        raise HTTPException(status_code=401, detail="missing authorization")

    if kind not in LOG_KINDS:
        raise HTTPException(status_code=400, detail=f"Unknown log kind '{kind}'.")

    def _tail_delta(previous: List[str], current: List[str]) -> List[str]:
        if not previous:
            return current
        max_overlap = min(len(previous), len(current))
        for size in range(max_overlap, 0, -1):
            if previous[-size:] == current[:size]:
                return current[size:]
        return current

    async def _generate():
        last_raw: List[str] = []
        loop = asyncio.get_running_loop()
        while not SHUTTING_DOWN.is_set():
            try:
                if await request.is_disconnected():
                    break
            except Exception:
                break
            try:
                raw = await loop.run_in_executor(
                    None, lambda: filter_log_lines(_kind_log_lines(kind, 200))
                )
                new_lines = _tail_delta(last_raw, raw)
                last_raw = raw
                if new_lines:
                    for line in new_lines:
                        yield f"data: {json.dumps({'line': line})}\n\n"
                    await asyncio.sleep(0.5)
                    continue
            except Exception:
                pass
            yield ": ping\n\n"
            await asyncio.sleep(1)

    return StreamingResponse(
        _generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# Request body models (OWASP A03) — unknown fields and malformed payloads → 422
# ---------------------------------------------------------------------------

class _StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class StartBody(_StrictBody):
    use_selection: bool = False
    module: str = ""
    submodule: str = ""


class DecisionBody(_StrictBody):
    decision: Literal["next", "auto", "ask", "stop", "select"]
    module: str = ""
    submodule: str = ""

    @field_validator("decision", mode="before")
    @classmethod
    def _normalise_decision(cls, v: Any) -> Any:
        return v.strip().lower() if isinstance(v, str) else v


class TargetStackBody(_StrictBody):
    value: str = Field(min_length=1)


class FrontendStyleBody(_StrictBody):
    value: str  # empty string disables the frontend style


class InputModeBody(_StrictBody):
    value: str = Field(min_length=1)
    viability_level: str = ""


class AgentModelsBody(_StrictBody):
    models: Dict[str, str]


class AgentRunnersBody(_StrictBody):
    runners: Dict[str, str]


class CopilotTokenBody(_StrictBody):
    token: str = Field(min_length=1, max_length=1000)


class CopilotLoginPollBody(_StrictBody):
    flow_id: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")


class ReopenBody(_StrictBody):
    module: str = ""
    submodule: str = ""
    scope: Literal["qa", "implement", "all"] = "qa"
    all_records: bool = False

    @field_validator("scope", mode="before")
    @classmethod
    def _strip_scope(cls, v: Any) -> Any:
        return v.strip() if isinstance(v, str) else v




class RunIntakeBody(_StrictBody):
    force: bool = False


class SaveContextBody(_StrictBody):
    project_name: Optional[str] = None
    strategy: Optional[str] = None
    viability_level: Optional[str] = None



# ---------------------------------------------------------------------------
# Phase 2: Config, Aborts, CodeGraph sync
# ---------------------------------------------------------------------------

def _project_config_path() -> Path:
    return project_root() / "project.config.json"


def _read_project_config() -> Dict[str, Any]:
    """project.config.json with the UI-managed values read from the shift88 database."""
    try:
        data = json.loads(_project_config_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot read project.config.json: {exc}") from exc
    return config_store.load_project_config(project_root(), data if isinstance(data, dict) else {})


def _write_project_config(data: Dict[str, Any]) -> None:
    config_store.save_project_config(project_root(), data)


def _frontend_style_options_for(root: Path) -> List[Dict[str, str]]:
    style_root = root / "orchestration" / "config" / "front-style"
    if not style_root.is_dir():
        return []
    options: List[Dict[str, str]] = []
    for style_dir in sorted((p for p in style_root.iterdir() if p.is_dir()), key=lambda p: p.name.lower()):
        try:
            has_files = any(style_dir.iterdir())
        except OSError:
            has_files = False
        if not has_files:
            continue
        profile = style_dir.name.strip()
        if profile:
            options.append({"label": profile, "profile": profile})
    return options


def _target_stack_config_payload(root: Path, data: Dict[str, Any]) -> Dict[str, Any]:
    registry = TargetStackRegistry(root, data)
    active_stack = registry.active_id()
    supported = registry.supported_ids()
    try:
        labels = registry.display_labels()
    except Exception:  # noqa: BLE001
        labels = [(stack_id, stack_id) for stack_id in supported]
    label_by_id = {str(stack_id): str(label or stack_id) for stack_id, label in labels}
    options = [
        {"id": stack_id, "label": label_by_id.get(stack_id, stack_id)}
        for stack_id in supported
    ]
    return {
        "active": active_stack,
        "active_label": label_by_id.get(active_stack, active_stack),
        "available": supported,
        "options": options,
    }


@app.get("/api/config", dependencies=[Depends(require_auth)])
def api_config_get() -> JSONResponse:
    root = project_root()
    try:
        data = _read_project_config()
    except ValueError as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=500)

    target_stack = _target_stack_config_payload(root, data)

    frontend = data.get("frontend") or {}
    style = frontend.get("style") if isinstance(frontend, dict) else {}
    if not isinstance(style, dict):
        style = {}
    style_enabled = bool(style.get("enabled"))
    style_selected = str(style.get("selected") or "")

    input_mode = ""
    input_mode_path = root / "pre-migration" / "selected-input-mode.json"
    try:
        im = json.loads(input_mode_path.read_text(encoding="utf-8"))
        input_mode = str(im.get("migration_input_mode") or im.get("strategy") or "")
    except (OSError, json.JSONDecodeError):
        pass

    try:
        engine = _engine()
        runtime = engine.runtime
        ready = llm_settings.ready_providers(root)
        agents_cfg = [
            _agent_config_payload(name, agent, engine, root, ready)
            for name, agent in runtime.agents.items()
        ]
        runners_info = {
            rname: {
                "available_models": list(rc.available_models or []),
                "default_model": rc.default_model or "",
            }
            for rname, rc in runtime.runners.items()
        }
        workflow_agents = dict(runtime.workflow_agents or {})
    except Exception:
        agents_cfg = []
        runners_info = {}
        workflow_agents = {}

    return _no_store({
        "ok": True,
        "target_stack": target_stack,
        "frontend_style": {
            "enabled": style_enabled,
            "selected": style_selected,
            "options": _frontend_style_options_for(root),
        },
        "input_mode": input_mode,
        "agents": agents_cfg,
        "runners": runners_info,
        "providers": _providers_info(root),
        "workflow_agents": workflow_agents,
    })


def _providers_info(root: Path) -> Dict[str, Any]:
    """Provider labels, readiness and last model list (cached, no network)."""
    info: Dict[str, Any] = {}
    for pid in llm_settings.PROVIDERS:
        errors = llm_settings.provider_errors(root, pid)
        info[pid] = {
            "label": llm_settings.PROVIDER_LABELS[pid],
            "ready": not errors,
            "message": errors[0] if errors else "",
            "models": llm_settings.cached_model_ids(root, pid) or [],
        }
    return info


def _agent_config_payload(name: str, agent: Any, engine: Any, root: Path, ready: List[str]) -> Dict[str, Any]:
    """Runner, provider and model of one agent. Models come only from the provider."""
    runner, provider, model = engine.agent_selection(name)
    models = llm_settings.cached_model_ids(root, provider) or []
    return {
        "name": name,
        "label": getattr(agent, "label", name),
        "runner": runner,
        "provider": provider,
        "model": model,
        "available_runners": list(getattr(agent, "available_runners", []) or []),
        # Only providers the user has added; the current one stays visible (flagged) if it was removed.
        "available_providers": list(dict.fromkeys([*ready, provider])),
        "available_models": models,
        "provider_ready": provider in ready,
    }


@app.post("/api/config/target-stack", dependencies=[Depends(require_auth)])
async def api_config_target_stack(body: TargetStackBody) -> JSONResponse:
    stack_id = body.value
    import stack_builder

    bad = next((e for e in stack_builder.list_stacks(project_root()) if e["id"] == stack_id and not e["valid"]), None)
    if bad:
        return _no_store({"ok": False, "error": f"Stack '{stack_id}' is invalid and cannot be activated: " + "; ".join(bad["errors"][:3])}, status_code=400)
    try:
        root = project_root()
        data = _read_project_config()
        marker_path = _engine().state_root / "stack.json"
        if marker_path.exists():
            try:
                marker = json.loads(marker_path.read_text(encoding="utf-8"))
                generated_language = str(marker.get("language") or "").strip()
                generated_stack_name = str(marker.get("stack_name") or "").strip()
                generated_stack_id = str(marker.get("stack_id") or "").strip()
            except Exception:
                generated_language = ""
                generated_stack_name = ""
                generated_stack_id = ""
            if generated_language:
                if not generated_stack_name:
                    try:
                        generated_stack_name = TargetStackRegistry(root, data).resolve(generated_stack_id).name
                    except Exception:
                        generated_stack_name = generated_language
                try:
                    new_language = TargetStackRegistry(root, data).resolve(stack_id).language
                except Exception:
                    new_language = ""
                if new_language and new_language != generated_language:
                    return _no_store(
                        {"ok": False, "error": f"Ya hay código generado en '{generated_stack_name}'. No es posible cambiar a un stack con un lenguaje diferente."},
                    )
        supported = TargetStackRegistry(root, data).supported_ids()
        if stack_id not in supported:
            return _no_store({"ok": False, "error": f"Unknown stack '{stack_id}'. Available: {supported}"}, status_code=400)
        data["target_stack"] = {"active": stack_id}
        _write_project_config(data)
        target_stack = _target_stack_config_payload(root, data)
    except ValueError as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=500)
    RUNS.record({"action": "config-target-stack", "ok": True, "value": stack_id})
    return _no_store({"ok": True, "active": stack_id, "target_stack": target_stack})


@app.post("/api/config/frontend-style", dependencies=[Depends(require_auth)])
async def api_config_frontend_style(body: FrontendStyleBody) -> JSONResponse:
    selected = body.value
    try:
        data = _read_project_config()
        frontend = data.setdefault("frontend", {})
        if not isinstance(frontend, dict):
            data["frontend"] = frontend = {}
        style = frontend.setdefault("style", {})
        if not isinstance(style, dict):
            frontend["style"] = style = {}
        style["enabled"] = bool(selected)
        style["selected"] = selected
        legacy = data.get("frontend_style")
        if isinstance(legacy, dict):
            legacy["enabled"] = style["enabled"]
            legacy["selected"] = selected
        _write_project_config(data)
    except ValueError as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=500)
    RUNS.record({"action": "config-frontend-style", "ok": True, "value": selected})
    return _no_store({"ok": True, "selected": selected})


@app.post("/api/config/input-mode", dependencies=[Depends(require_auth)])
async def api_config_input_mode(body: InputModeBody) -> JSONResponse:
    strategy = body.value
    viability = body.viability_level
    root = project_root()
    sel_path = root / "pre-migration" / "selected-input-mode.json"
    doc_idx = root / "pre-migration" / "documentation-index" / "launcher" / "modules-index.json"
    try:
        sel_path.parent.mkdir(parents=True, exist_ok=True)
        doc_rel = str(doc_idx.relative_to(root)) if doc_idx.exists() else "pre-migration/documentation-index/launcher/modules-index.json"
        sel_path.write_text(json.dumps({
            "schema_version": "1.0", "strategy": strategy,
            "migration_input_mode": "DOCUMENTATION",
            "viability_level": viability, "documentation_index": doc_rel,
        }, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=500)
    RUNS.record({"action": "config-input-mode", "ok": True, "value": strategy})
    return _no_store({"ok": True, "strategy": strategy})


@app.get("/api/config/agent-models", dependencies=[Depends(require_auth)])
def api_config_agent_models_get() -> JSONResponse:
    """Get persisted agent model configuration (centralized in core)."""
    try:
        models = _engine().agent_models_get()
        return _no_store({"ok": True, "models": models})
    except Exception as exc:  # noqa: BLE001
        return _no_store({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/api/config/agent-models", dependencies=[Depends(require_auth)])
async def api_config_agent_models_set(body: AgentModelsBody) -> JSONResponse:
    """Persist agent model selections (centralized in core)."""
    models_dict = body.models
    try:
        _engine().agent_models_set(models_dict)
        RUNS.record({"action": "config-agent-models", "ok": True, "count": len(models_dict)})
        return _no_store({"ok": True, "models": models_dict})
    except Exception as exc:  # noqa: BLE001
        return _no_store({"ok": False, "error": str(exc)}, status_code=500)


@app.get("/api/config/agent-runners", dependencies=[Depends(require_auth)])
def api_config_agent_runners_get() -> JSONResponse:
    """Get persisted agent runner configuration (centralized in core)."""
    try:
        runners = _engine().agent_runners_get()
        return _no_store({"ok": True, "runners": runners})
    except Exception as exc:  # noqa: BLE001
        return _no_store({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/api/config/agent-runners", dependencies=[Depends(require_auth)])
async def api_config_agent_runners_set(body: AgentRunnersBody) -> JSONResponse:
    """Persist agent runner selections (centralized in core)."""
    runners_dict = body.runners
    try:
        _engine().agent_runners_set(runners_dict)
        RUNS.record({"action": "config-agent-runners", "ok": True, "count": len(runners_dict)})
        return _no_store({"ok": True, "runners": runners_dict})
    except Exception as exc:  # noqa: BLE001
        return _no_store({"ok": False, "error": str(exc)}, status_code=500)


class AgentProvidersBody(_StrictBody):
    providers: Dict[str, str]

    @field_validator("providers")
    @classmethod
    def _known(cls, value: Dict[str, str]) -> Dict[str, str]:
        cleaned: Dict[str, str] = {}
        for agent, provider in value.items():
            pid = llm_settings.normalize_provider(provider)
            if not pid:
                raise ValueError(f"Unknown provider {provider!r} for agent {agent!r}; expected one of {list(llm_settings.PROVIDERS)}")
            cleaned[str(agent)] = pid
        return cleaned


@app.get("/api/config/agent-providers", dependencies=[Depends(require_auth)])
def api_config_agent_providers_get() -> JSONResponse:
    """Persisted per-agent AI provider (copilot)."""
    try:
        return _no_store({"ok": True, "providers": _engine().agent_providers_get()})
    except Exception as exc:  # noqa: BLE001
        return _no_store({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/api/config/agent-providers", dependencies=[Depends(require_auth)])
async def api_config_agent_providers_set(body: AgentProvidersBody) -> JSONResponse:
    """Persist per-agent AI provider selections to project.config.json."""
    try:
        _engine().agent_providers_set(body.providers)
        RUNS.record({"action": "config-agent-providers", "ok": True, "count": len(body.providers)})
        return _no_store({"ok": True, "providers": body.providers})
    except Exception as exc:  # noqa: BLE001
        return _no_store({"ok": False, "error": str(exc)}, status_code=500)


# ── AI providers (GitHub Copilot) ─────────────────────────────
# Credentials configured here serve every runner (each agent picks runner and
# provider) and win over .env. Secrets never leave the server: no API key,
# GitHub token or device code is ever returned.

_LLM_PROVIDERS = ("copilot",)


def _llm_status_payload() -> Dict[str, Any]:
    return {"ok": True, "providers": llm_settings.provider_status(project_root())}


@app.get("/api/llm/providers", dependencies=[Depends(require_auth)])
def api_llm_providers() -> JSONResponse:
    """Status of each provider: configured / ready, where the values come from, Copilot account."""
    try:
        return _no_store(_llm_status_payload())
    except Exception as exc:  # noqa: BLE001
        return _no_store({"ok": False, "error": str(exc)}, status_code=500)


@app.get("/api/llm/providers/{provider_id}/models", dependencies=[Depends(require_auth)])
def api_llm_provider_models(provider_id: str, refresh: bool = False) -> JSONResponse:
    """Models offered by a provider (Copilot: discovered through the CLI)."""
    pid = str(provider_id or "").strip().lower()
    if pid not in _LLM_PROVIDERS:
        return _no_store({"ok": False, "error": f"Unknown provider: {provider_id}"}, status_code=404)
    root = project_root()
    try:
        catalog = llm_settings.provider_models(root, pid, refresh=refresh)
    except Exception as exc:  # noqa: BLE001
        return _no_store({"ok": False, "provider": pid, "models": [], "error": str(exc)}, status_code=500)
    return _no_store({"ok": bool(catalog["models"]), "provider": pid, **catalog})


@app.post("/api/llm/copilot/login", dependencies=[Depends(require_auth)])
@_limiter.limit("5/minute")
def api_llm_copilot_login(request: Request) -> JSONResponse:  # noqa: ARG001 — `request` required by slowapi
    """Start the GitHub device flow: returns the URL and the code the user enters on GitHub."""
    try:
        flow = llm_settings.start_copilot_login()
    except llm_settings.LLMSettingsError as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=502)
    RUNS.record({"action": "copilot-login-started", "ok": True})
    return _no_store({"ok": True, **flow})


@app.post("/api/llm/copilot/login/poll", dependencies=[Depends(require_auth)])
def api_llm_copilot_login_poll(body: CopilotLoginPollBody) -> JSONResponse:
    """Poll the device flow (at most one GitHub call per interval)."""
    result = llm_settings.poll_copilot_login(project_root(), body.flow_id)
    if result.get("status") == "authorized":
        RUNS.record({"action": "copilot-login", "ok": True})
    return _no_store({"ok": result.get("status") not in {"error", "unknown"}, **result})


@app.post("/api/llm/copilot/token", dependencies=[Depends(require_auth)])
@_limiter.limit("10/minute")
def api_llm_copilot_token(request: Request, body: CopilotTokenBody) -> JSONResponse:  # noqa: ARG001 — slowapi
    """Store a GitHub token for the Copilot CLI (fine-grained PAT with 'Copilot Requests')."""
    try:
        llm_settings.save_copilot_token(project_root(), body.token, method="token")
    except llm_settings.LLMSettingsError as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=400)
    except OSError as exc:
        return _no_store({"ok": False, "error": f"Could not store the Copilot token: {exc}"}, status_code=500)
    RUNS.record({"action": "copilot-token-saved", "ok": True})
    return _no_store(_llm_status_payload())


@app.post("/api/llm/copilot/logout", dependencies=[Depends(require_auth)])
def api_llm_copilot_logout() -> JSONResponse:
    """Forget the Copilot token saved from the dashboard (a token in .env stays in use)."""
    try:
        removed = llm_settings.clear_copilot(project_root())
    except OSError as exc:
        return _no_store({"ok": False, "error": f"Could not remove the Copilot token: {exc}"}, status_code=500)
    RUNS.record({"action": "copilot-logout", "ok": True})
    return _no_store({**_llm_status_payload(), "removed": removed})


@app.get("/api/project-setup", dependencies=[Depends(require_auth)])
def api_project_setup_get() -> JSONResponse:
    """Project name/slug, output repository and Setup/Start gating state."""
    try:
        return _no_store({"ok": True, **_project_setup_status()})
    except ValueError as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/api/project-setup", dependencies=[Depends(require_auth)])
async def api_project_setup_set(request: Request) -> JSONResponse:
    """Persist project name/slug, output repository (centralized in core)."""
    payload = await _read_json(request)
    fields = {key: payload.get(key) for key in ("name", "slug", "active_app", "repository") if key in payload}
    if any(not isinstance(value, str) for value in fields.values()):
        return _no_store({"ok": False, "error": "name, slug, active_app, repository must be strings"}, status_code=400)
    if RUNS.is_running():
        return _no_store({"ok": False, "error": "Cannot change project setup while a run is active"}, status_code=409)
    try:
        result = save_project_setup(project_root(), generated_root=_engine().paths.generated_root, **fields)
    except ProjectSetupLocked as exc:
        return _no_store({"ok": False, "locked": True, "error": str(exc)}, status_code=409)
    except ValueError as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=400)
    RUNS.record({"action": "project-setup", "ok": True, "changed": result["changed"]})
    return _no_store({"ok": True, **_project_setup_status(), "changed": result["changed"]})



_OUTPUT_FIX_FIELDS = {"output_git": ("repository",)}


@app.post("/api/output-config", dependencies=[Depends(require_auth)])
async def api_output_config_set(request: Request) -> JSONResponse:
    """Fix the output destination, only the part the last run failed on (git URL)."""
    payload = await _read_json(request)
    fields = {key: payload.get(key) for key in ("repository",) if key in payload}
    if not fields or any(not isinstance(value, str) for value in fields.values()):
        return _no_store({"ok": False, "error": "repository must be a string"}, status_code=400)
    if RUNS.is_running():
        return _no_store({"ok": False, "error": "Cannot change the output destination while a run is active"}, status_code=409)
    run_id = str(_engine().state_data().get("run_id") or "").strip()
    summary = read_terminal_summary(project_root(), run_id) if run_id and read_terminal_summary else None
    kind = str(((summary or {}).get("failure") or {}).get("kind") or "")
    if not kind or any(key not in _OUTPUT_FIX_FIELDS.get(kind, ()) for key in fields):
        return _no_store({"ok": False, "error": "This setting can only be edited to fix the failed output check."}, status_code=409)
    try:
        result = save_output_settings(project_root(), **fields)
    except ValueError as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=400)
    RUNS.record({"action": "output-config", "ok": True, "changed": result["changed"]})
    return _no_store({"ok": True, **_project_setup_status(), "changed": result["changed"]})


@app.post("/api/source-repo", dependencies=[Depends(require_auth)])
async def api_source_repo_set(request: Request) -> JSONResponse:
    """Remember the source repository URL/branch typed in Setup (not locked by output)."""
    payload = await _read_json(request)
    fields = {key: payload.get(key) for key in ("repository", "branch") if key in payload}
    if any(not isinstance(value, str) for value in fields.values()):
        return _no_store({"ok": False, "error": "repository and branch must be strings"}, status_code=400)
    try:
        saved = save_source_repo(project_root(), **fields)
    except ValueError as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=400)
    return _no_store({"ok": True, "source_repository": saved["repository"], "source_branch": saved["branch"]})


@app.get("/api/aborts", dependencies=[Depends(require_auth)])
def api_aborts(reopenable_only: bool = False) -> JSONResponse:
    try:
        records = _engine().abort_records()
    except Exception as exc:  # noqa: BLE001
        return _no_store({"ok": False, "error": str(exc)}, status_code=500)
    if reopenable_only:
        records = [r for r in records if r.reopenable]
    return _no_store({"ok": True, "count": len(records), "items": [r.__dict__ for r in records]})


@app.post("/api/aborts/reopen", dependencies=[Depends(require_auth)])
async def api_aborts_reopen(body: ReopenBody) -> JSONResponse:
    module_query = body.module
    submodule_query = body.submodule
    try:
        rc = _engine().reopen_abort(
            module_query=module_query,
            submodule_query=submodule_query,
            scope=body.scope,
            all_records=body.all_records,
        )
    except core.MgError as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        return _no_store({"ok": False, "error": str(exc)}, status_code=500)
    RUNS.record({"action": "reopen-abort", "ok": True, "module": module_query, "submodule": submodule_query})
    return _no_store({"ok": rc == 0, "returncode": rc})


@app.post("/api/codegraph-sync", dependencies=[Depends(require_auth)])
@_limiter.limit("5/minute")
def api_codegraph_sync(request: Request) -> JSONResponse:  # noqa: ARG001 — `request` required by slowapi
    if RUNS.is_running():
        return _no_store({"ok": False, "error": "Cannot sync CodeGraph while a migration run is active."})

    def _run() -> None:
        try:
            _engine().codegraph_sync()
            RUNS.record({"action": "codegraph-sync-done", "ok": True})
        except Exception as exc:  # noqa: BLE001
            RUNS.record({"action": "codegraph-sync-done", "ok": False, "error": str(exc)})

    _spawn_background("codegraph-sync", _run)
    RUNS.record({"action": "codegraph-sync", "ok": True, "queued": True})
    return _no_store({"ok": True, "queued": True})


# ---------------------------------------------------------------------------
# Phase 3: Preflight wizard
# ---------------------------------------------------------------------------

class PreflightManager:
    """Manages a single long-running preflight operation (intake, clone, import)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._op_status: Dict[str, Any] = {"status": "idle"}
        self._messages: List[str] = []
        self.last_intake: Optional[Any] = None

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def op_status(self) -> Dict[str, Any]:
        s = dict(self._op_status)
        if s.get("status") == "running":
            s["messages"] = list(self._messages[-40:])
        return s

    def set_progress(self, label: str, percent: int) -> None:
        """Update the label/percent of the running operation (thread-safe)."""
        with self._lock:
            if self._op_status.get("status") == "running":
                self._op_status = {
                    **self._op_status,
                    "label": label,
                    "percent": max(int(self._op_status.get("percent") or 0), min(99, max(0, percent))),
                    "updated_at": time.time(),
                }

    def add_message(self, line: str) -> None:
        """Append a human-readable status line to the running operation (thread-safe)."""
        text = "".join(ch if ch.isprintable() else " " for ch in str(line or ""))
        stripped = text.strip()
        if not stripped:
            return
        with self._lock:
            if self._op_status.get("status") == "running":
                self._messages.append(stripped)
                if len(self._messages) > 200:
                    self._messages = self._messages[-200:]

    def submit(self, name: str, fn) -> Dict[str, Any]:
        with self._lock:
            if self.is_running():
                return {"ok": False, "error": f"Operation in progress: {self._op_status.get('operation', '')}"}
            try:
                workspace_lock = acquire_workspace_lock(_engine().paths.pre_migration_root, f"preflight-{name}")
            except (WorkspaceLockError, OSError, ValueError) as exc:
                return {"ok": False, "error": str(exc)}
            now = time.time()
            self._messages = []
            self._op_status = {"status": "running", "operation": name, "label": "", "percent": 0, "started_at": now, "updated_at": now}

            def _target() -> None:
                try:
                    result = fn()
                    result = result or {}
                    if result.get("success") is False:
                        raise ValueError("; ".join(result.get("errors") or ["Setup validation failed."]))
                    self._op_status = {"status": "done", "ok": True, "operation": name, "percent": 100, "finished_at": time.time(), **result}
                except Exception as exc:  # noqa: BLE001
                    self._op_status = {"status": "error", "ok": False, "operation": name, "error": str(exc), "finished_at": time.time()}
                finally:
                    workspace_lock.release()

            self._thread = threading.Thread(target=_target, name=f"preflight-{name}", daemon=True)
            try:
                self._thread.start()
            except RuntimeError as exc:
                workspace_lock.release()
                self._op_status = {"status": "error", "ok": False, "operation": name, "error": str(exc), "finished_at": time.time()}
                return {"ok": False, "error": str(exc)}
        return {"ok": True, "queued": True, "operation": name}


PREFLIGHT = PreflightManager()


# ---------------------------------------------------------------------------
# Product jobs: code analysis (Code2Doc) and Stack Builder.
# Independent of the migration run: own thread, own state, own logs.
# ---------------------------------------------------------------------------

class _ProductJob:
    """One background job at a time (analysis or stack build) with cooperative stop."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()

    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, fn: Callable[[threading.Event], Any]) -> bool:
        with self._lock:
            if self.running():
                return False
            self._stop = threading.Event()
            stop = self._stop

            def _target() -> None:
                try:
                    fn(stop)
                except Exception:  # noqa: BLE001 - the job records its own failure
                    logging.getLogger(__name__).exception("%s job failed", self.name)

            self._thread = threading.Thread(target=_target, name=f"job-{self.name}", daemon=True)
            self._thread.start()
            return True

    def stop(self) -> bool:
        if not self.running():
            return False
        self._stop.set()
        return True


ANALYSIS_JOB = _ProductJob("analysis")
STACK_BUILDER_JOB = _ProductJob("stack-builder")


def _analysis_availability(root: Path) -> Dict[str, Any]:
    try:
        import code_analysis

        return code_analysis.availability(root)
    except Exception as exc:  # noqa: BLE001
        return {"state": "none", "docs": False, "code": False, "can_start": False, "reason": str(exc)}


def _analyst_selection_summary(root: Path) -> Dict[str, Any]:
    from agent_step import resolve_selection

    sel = resolve_selection(root, fetch_missing=False)
    return {"runner": sel.runner, "provider": sel.provider, "model": sel.model, "errors": sel.errors}


def _skill_creator_selection_summary(root: Path) -> Dict[str, Any]:
    from agent_step import resolve_selection

    sel = resolve_selection(root, fetch_missing=False, agent_name="skill_creator")
    return {"runner": sel.runner, "provider": sel.provider, "model": sel.model, "errors": sel.errors}


class ProjectResetBody(_StrictBody):
    confirm: bool = False
    slug: str = Field(default="", max_length=200)
    keep_config: bool = False


def _project_info() -> Dict[str, Any]:
    import project_reset

    engine = _engine()
    return project_reset.inspect_project(project_root(), engine.paths.generated_root, engine.paths.output_root)


def _project_conflict() -> Optional[JSONResponse]:
    """409 when the data on disk belongs to another project than the configured one."""
    import project_reset

    info = _project_info()
    if not project_reset.conflict(info):
        return None
    return _no_store({
        "ok": False,
        "code": "project_exists",
        "error": "Data from another project exists. Reset it (explicit confirmation required) to continue.",
        "existing": info,
    }, status_code=409)


def _stamp_project() -> None:
    import project_reset

    project_reset.stamp_project(project_root(), _engine().paths.output_root)


@app.get("/api/project/existing", dependencies=[Depends(require_auth)])
def api_project_existing() -> JSONResponse:
    """Previous-project report: owner, what would be deleted and whether a run blocks the reset."""
    import project_reset

    info = _project_info()
    return _no_store({"ok": True, **info, "conflict": project_reset.conflict(info),
                      "running": RUNS.is_running() or ANALYSIS_JOB.running()})


@app.post("/api/project/reset", dependencies=[Depends(require_auth)])
def api_project_reset(body: ProjectResetBody) -> JSONResponse:
    """Delete the previous project's data. Stacks, agent settings and credentials are never touched.

    Requires ``confirm: true`` and ``slug`` equal to the existing project's slug. With
    ``keep_config`` only the data is deleted and the current configuration is kept.
    """
    import project_reset

    if RUNS.is_running() or ANALYSIS_JOB.running():
        return _no_store({"ok": False, "error": "Stop the running migration or analysis before resetting the project."}, status_code=409)
    info = _project_info()
    if not body.confirm:
        return _no_store({"ok": False, "error": "Explicit confirmation is required (confirm: true).", "existing": info}, status_code=400)
    if body.slug != info["slug"]:
        return _no_store({"ok": False, "error": "The confirmation does not match the existing project slug.", "existing": info}, status_code=400)
    try:
        result = project_reset.reset_project(project_root(), _engine().paths.output_root, keep_config=body.keep_config)
    except (OSError, RuntimeError, ValueError) as exc:
        return _no_store({"ok": False, "error": f"Reset failed: {exc}"}, status_code=500)
    RUNS.record({"action": "project-reset", "ok": True, "previous": info["slug"]})
    return _no_store({"ok": True, **result, "previous": {"slug": info["slug"], "name": info["name"]}})


class AnalysisStartBody(_StrictBody):
    language: str = Field(default="English", max_length=40)
    steps: Optional[List[str]] = None
    resume: bool = False


@app.get("/api/analysis/status", dependencies=[Depends(require_auth)])
def api_analysis_status() -> JSONResponse:
    import code_analysis

    root = project_root()
    state = code_analysis.read_state(root)
    if state.get("status") == "running" and not ANALYSIS_JOB.running():
        state = {**state, "status": "stopped", "errors": ["The analysis was interrupted; start it again to resume."]}
    return _no_store({
        "ok": True,
        "availability": code_analysis.availability(root),
        "state": state,
        "running": ANALYSIS_JOB.running(),
        "can_resume": (not ANALYSIS_JOB.running()) and code_analysis.can_resume(root),
        "agent": {**_analyst_selection_summary(root), "name": "analyst"},
    })


@app.post("/api/analysis/start", dependencies=[Depends(require_auth)])
def api_analysis_start(body: AnalysisStartBody) -> JSONResponse:
    import code_analysis

    root = project_root()
    clash = _project_conflict()
    if clash is not None:
        return clash
    avail = code_analysis.availability(root)
    if not avail["can_start"]:
        return _no_store({"ok": False, "error": avail["reason"]}, status_code=409)
    selection = _analyst_selection_summary(root)
    if selection["errors"]:
        return _no_store({"ok": False, "error": "; ".join(selection["errors"])}, status_code=409)
    if body.steps:
        unknown = [s for s in body.steps if s not in {d.id for d in code_analysis.STEPS}]
        if unknown:
            return _no_store({"ok": False, "error": f"Unknown steps: {unknown}"}, status_code=400)

    def _run(stop: threading.Event) -> None:
        code_analysis.run_analysis(root, language=body.language, stop_event=stop, only_steps=body.steps, resume=body.resume)

    _stamp_project()
    if not ANALYSIS_JOB.start(_run):
        return _no_store({"ok": False, "error": "An analysis is already running."}, status_code=409)
    RUNS.record({"action": "analysis-start", "ok": True})
    return _no_store({"ok": True, "queued": True})


@app.post("/api/analysis/stop", dependencies=[Depends(require_auth)])
def api_analysis_stop() -> JSONResponse:
    return _no_store({"ok": ANALYSIS_JOB.stop(), "running": ANALYSIS_JOB.running()})


class AnalysisPublishBody(_StrictBody):
    replace: bool = False


@app.post("/api/analysis/publish", dependencies=[Depends(require_auth)])
def api_analysis_publish(body: AnalysisPublishBody) -> JSONResponse:
    import code_analysis

    if ANALYSIS_JOB.running():
        return _no_store({"ok": False, "error": "The analysis is still running."}, status_code=409)
    result = code_analysis.publish(project_root(), replace=body.replace)
    RUNS.record({"action": "analysis-publish", "ok": bool(result.get("ok")), "replaced": result.get("replaced")})
    return _no_store(result, status_code=200 if result.get("ok") else 409)


@app.post("/api/analysis/clean", dependencies=[Depends(require_auth)])
def api_analysis_clean() -> JSONResponse:
    import code_analysis

    if ANALYSIS_JOB.running():
        return _no_store({"ok": False, "error": "Stop the analysis before cleaning."}, status_code=409)
    result = code_analysis.clean(project_root())
    RUNS.record({"action": "analysis-clean", "ok": True})
    return _no_store(result)


class StackBuildBody(_StrictBody):
    spec: Dict[str, Any]


class StackSkillBody(_StrictBody):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)

    stack_id: str = Field(default="", max_length=41)
    skill_id: str = Field(default="", max_length=61)
    name: str = Field(default="", max_length=120)
    description: str = Field(default="", max_length=2048)
    request: str = Field(default="", max_length=65536)
    content: str = Field(default="", max_length=1048576)


class StackDraftBody(_StrictBody):
    name: str = Field(max_length=120)
    description: str = Field(max_length=2048)


@app.post("/api/stack-builder/stack/drafts", dependencies=[Depends(require_auth)])
def api_stack_draft_create(body: StackDraftBody) -> JSONResponse:
    import stack_skill_editor

    return _stack_package_call(lambda: stack_skill_editor.create_stack(
        project_root(), body.name, body.description))


@app.get("/api/stack-builder/skill/catalog", dependencies=[Depends(require_auth)])
def api_stack_skill_catalog(stack_id: str) -> JSONResponse:
    import stack_builder as sb

    manifest = sb.TargetStackRegistry(project_root())._discovered_manifests().get(stack_id)  # noqa: SLF001
    if manifest is None or manifest.parent.is_symlink():
        return _no_store({"ok": False, "error": "Stack not found."}, status_code=404)
    skills = []
    for path in sorted((manifest.parent / "skills").glob("*.yaml")):
        if path.is_symlink():
            continue
        data = sb._load(path)
        skills.append({"id": path.stem, "title": str(data.get("title") or path.stem),
                       "content": path.read_text(encoding="utf-8"),
                       "is_definition": isinstance(data.get("target_stack_definition") or data.get("stack_definition"), dict)})
    return _no_store({"ok": True, "skills": skills})


@app.post("/api/stack-builder/skill/prompt", dependencies=[Depends(require_auth)])
def api_stack_skill_prompt(body: StackSkillBody) -> JSONResponse:
    import stack_skill_editor
    from stack_builder_packages import PackageError

    try:
        return _no_store({"ok": True, "prompt": stack_skill_editor.prompt(
            project_root(), body.stack_id, body.name, body.description, body.request, body.skill_id)})
    except (PackageError, StackSecurityError) as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=400)


@app.post("/api/stack-builder/skill/generate", dependencies=[Depends(require_auth)])
async def api_stack_skill_generate(body: StackSkillBody) -> JSONResponse:
    import stack_skill_editor
    from stack_builder_packages import PackageError
    from starlette.concurrency import run_in_threadpool

    if STACK_BUILDER_JOB.running():
        return _no_store({"ok": False, "error": "A stack build is running."}, status_code=409)
    try:
        content = await run_in_threadpool(
            stack_skill_editor.generate, project_root(), stack_id=body.stack_id,
            name=body.name, description=body.description, request=body.request, skill_id=body.skill_id)
        return _no_store({"ok": True, "content": content})
    except (PackageError, StackSecurityError) as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=400)


@app.get("/api/stack-builder/skill/progress", dependencies=[Depends(require_auth)])
def api_stack_skill_progress() -> JSONResponse:
    import skill_progress

    return _no_store({"ok": True, **skill_progress.snapshot()})


@app.post("/api/stack-builder/skill/validate", dependencies=[Depends(require_auth)])
def api_stack_skill_validate(body: StackSkillBody, publish: bool = False) -> JSONResponse:
    import stack_skill_editor
    from stack_builder_packages import PackageError

    def run() -> Dict[str, Any]:
        import skill_progress

        skill_progress.begin("Saving the skill" if publish else "Starting validation")
        try:
            return stack_skill_editor.validate(
                project_root(), stack_id=body.stack_id, name=body.name,
                description=body.description, content=body.content, publish=publish, skill_id=body.skill_id)
        except StackSecurityError as exc:
            raise PackageError(str(exc)) from exc

    return _stack_package_call(run)


@app.delete("/api/stack-builder/skill", dependencies=[Depends(require_auth)])
def api_stack_skill_delete(stack_id: str, skill_id: str, confirm: bool = False) -> JSONResponse:
    import stack_builder
    import stack_skill_editor

    if not confirm:
        return _no_store({"ok": False, "error": "Confirm skill deletion explicitly."}, status_code=400)
    root = project_root()
    if RUNS.is_running() and stack_builder.active_stack(root) == stack_id:
        return _no_store({"ok": False, "error": "The stack is in use by a running migration."}, status_code=409)
    return _stack_package_call(lambda: stack_skill_editor.delete(root, stack_id, skill_id))


@app.get("/api/stack-builder/schema", dependencies=[Depends(require_auth)])
def api_stack_builder_schema() -> JSONResponse:
    import stack_builder
    import stack_builder_intake
    import stack_skill_editor
    from stack_builder_packages import storage_info

    root = project_root()
    return _no_store({"ok": True, **stack_builder.spec_schema(),
                      "stacks": stack_builder.existing_stacks(root),
                      "draft_stacks": stack_skill_editor.draft_stacks(root),
                      "storage": storage_info(root),
                      "intake": stack_builder_intake.schema(root),
                      "agent": {**_skill_creator_selection_summary(root), "name": "skill_creator"}})


@app.get("/api/stack-builder/stacks", dependencies=[Depends(require_auth)])
def api_stack_builder_stacks() -> JSONResponse:
    """Stack catalog: every stack found in the stacks directory, with provenance and validity."""
    import stack_builder

    return _no_store({"ok": True, "stacks": stack_builder.list_stacks(project_root()), "dir": stack_builder.STACKS_REL})


@app.post("/api/stack-builder/refresh", dependencies=[Depends(require_auth)])
def api_stack_builder_refresh() -> JSONResponse:
    """Re-scan the stacks directory (same hook that runs at startup)."""
    import stack_builder

    try:
        return _no_store({"ok": True, **stack_builder.sync_stacks(project_root())})
    except RuntimeError as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=409)


class StackDirectoryBody(_StrictBody):
    directory: str = Field(min_length=1, max_length=4096)
    publish: bool = False


async def _stack_intake_body(request: Request) -> Dict[str, Any]:
    from stack_builder_security import MAX_REQUEST_BYTES, _pairs, intake

    if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/json":
        raise StackSecurityError("security.content_type", "Use application/json for stack information.")
    content = await request.body()
    if len(content) > MAX_REQUEST_BYTES:
        raise StackSecurityError("security.size", "Request exceeds 6 MiB.")
    try:
        raw = json.loads(content.decode("utf-8"), object_pairs_hook=_pairs)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise StackSecurityError("security.json", "Invalid UTF-8 JSON request.") from exc
    intake(raw)
    return raw


@app.post("/api/stack-builder/intake/check", dependencies=[Depends(require_auth)])
async def api_stack_intake_check(request: Request) -> JSONResponse:
    import stack_builder_intake
    from starlette.concurrency import run_in_threadpool

    raw = await _stack_intake_body(request)
    return await run_in_threadpool(_stack_package_call, lambda: stack_builder_intake.check(project_root(), raw))


@app.post("/api/stack-builder/intake/build", dependencies=[Depends(require_auth)])
async def api_stack_intake_build(request: Request) -> JSONResponse:
    import stack_builder
    import stack_builder_intake
    from stack_builder_security import intake
    from starlette.concurrency import run_in_threadpool

    raw = await _stack_intake_body(request)
    data = intake(raw)
    root = project_root()
    if data["package"] is not None:
        return await run_in_threadpool(_stack_package_call, lambda: stack_builder_intake.check(root, raw, publish=True))
    if STACK_BUILDER_JOB.running():
        return _no_store({"ok": False, "error": "A stack build is already running."}, status_code=409)
    selection = _skill_creator_selection_summary(root)
    if selection["errors"]:
        return _no_store({"ok": False, "error": "; ".join(selection["errors"])}, status_code=409)
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]

    def _run(stop: threading.Event) -> None:
        stack_builder_intake.build(root, raw, run_id, stop_event=stop)

    if not STACK_BUILDER_JOB.start(_run):
        return _no_store({"ok": False, "error": "A stack build is already running."}, status_code=409)
    RUNS.record({"action": "stack-builder-intake", "ok": True, "value": stack_builder.slugify_id(data["name"])})
    return _no_store({"ok": True, "queued": True, "run_id": run_id, "status": "running"})


def _stack_package_call(call: Callable[[], Dict[str, Any]]) -> JSONResponse:
    from stack_builder_packages import PackageError

    if STACK_BUILDER_JOB.running():
        return _no_store({"ok": False, "error": "A stack build is running."}, status_code=409)
    try:
        result = call()
    except FileExistsError as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=409)
    except PackageError as exc:
        logging.getLogger(__name__).warning("Create Skill rejected package input")
        return _no_store({"ok": False, "error": str(exc)}, status_code=400)
    except (OSError, sqlite3.Error) as exc:
        logging.getLogger(__name__).exception("stack package operation failed")
        return _no_store({"ok": False, "error": f"Stack storage operation failed: {exc}"}, status_code=500)
    if result["status"] != "ready":
        RUNS.record({"action": "stack-package-" + result["status"], "ok": result["status"] != "invalid",
                     "value": result["stack_id"]})
    return _no_store({"ok": result["status"] != "invalid", **result})


@app.post("/api/stack-builder/packages/directory", dependencies=[Depends(require_auth)])
def api_stack_builder_directory(body: StackDirectoryBody) -> JSONResponse:
    from stack_builder_packages import import_directory

    return _stack_package_call(lambda: import_directory(project_root(), body.directory, publish=body.publish))


@app.post("/api/stack-builder/packages/upload", dependencies=[Depends(require_auth)])
async def api_stack_builder_upload(request: Request, publish: bool = False) -> JSONResponse:
    from stack_builder_packages import MAX_ARCHIVE_BYTES, import_zip

    if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/zip":
        return _no_store({"ok": False, "error": "Upload a ZIP with Content-Type: application/zip."}, status_code=415)
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > MAX_ARCHIVE_BYTES:
            return _no_store({"ok": False, "error": "ZIP upload exceeds 4 MiB."}, status_code=413)
        content.extend(chunk)
    # File validation/copying is blocking; keep it off the event loop.
    from starlette.concurrency import run_in_threadpool

    return await run_in_threadpool(_stack_package_call, lambda: import_zip(project_root(), bytes(content), publish=publish))


@app.get("/api/stack-builder/stacks/{stack_id}/download", dependencies=[Depends(require_auth)])
def api_stack_builder_download(stack_id: str) -> Any:
    from stack_builder_packages import PackageError, export_zip

    try:
        content = export_zip(project_root(), stack_id)
    except KeyError as exc:
        return _no_store({"ok": False, "error": str(exc.args[0])}, status_code=404)
    except (PackageError, OSError) as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=400)
    return StreamingResponse(io.BytesIO(content), media_type="application/zip",
                             headers={"Content-Disposition": f'attachment; filename="{stack_id}.zip"',
                                      "Cache-Control": "no-store"})


@app.post("/api/stack-builder/stacks/{stack_id}/validate", dependencies=[Depends(require_auth)])
def api_stack_builder_validate(stack_id: str) -> JSONResponse:
    import stack_builder

    report = stack_builder.validate_stack(project_root(), stack_id)
    return _no_store({"ok": report["valid"], "status": "validated" if report["valid"] else "invalid",
                      "stack_id": stack_id, "validation": report})


@app.delete("/api/stack-builder/stacks/{stack_id}", dependencies=[Depends(require_auth)])
def api_stack_builder_delete(stack_id: str) -> JSONResponse:
    """Delete a generated stack and deselect it if it was active. Shipped stacks are protected."""
    import stack_builder

    if STACK_BUILDER_JOB.running():
        return _no_store({"ok": False, "error": "A stack build is running."}, status_code=409)
    root = project_root()
    if RUNS.is_running() and stack_builder.active_stack(root) == stack_id:
        return _no_store({"ok": False, "error": "The stack is in use by a running migration."}, status_code=409)
    try:
        result = stack_builder.delete_stack(root, stack_id)
    except KeyError as exc:
        return _no_store({"ok": False, "error": str(exc.args[0])}, status_code=404)
    except PermissionError as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=403)
    except RuntimeError as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=409)
    except OSError as exc:
        return _no_store({"ok": False, "error": f"Delete failed: {exc}"}, status_code=500)
    RUNS.record({"action": "stack-delete", "ok": True, "value": stack_id})
    return _no_store({"ok": True, **result})


@app.get("/api/stack-builder/status", dependencies=[Depends(require_auth)])
def api_stack_builder_status(run_id: str = "") -> JSONResponse:
    import stack_builder

    root = project_root()
    result = stack_builder.read_result(root, run_id)
    if result.get("status") == "running" and not STACK_BUILDER_JOB.running():
        result = {**result, "status": "failed", "errors": ["The stack build was interrupted."]}
    return _no_store({"ok": True, "result": result, "running": STACK_BUILDER_JOB.running()})


@app.get("/api/stack-builder/runs", dependencies=[Depends(require_auth)])
def api_stack_builder_runs() -> JSONResponse:
    import stack_builder

    return _no_store({"ok": True, "runs": stack_builder.list_runs(project_root())})


@app.post("/api/stack-builder/check", dependencies=[Depends(require_auth)])
def api_stack_builder_check(body: StackBuildBody) -> JSONResponse:
    """Deterministic sufficiency check only (no agent run)."""
    import stack_builder
    from stack_builder_security import inspect

    inspect(body.spec)
    spec = stack_builder.normalize_spec(body.spec)
    missing = stack_builder.precheck(project_root(), spec)
    return _no_store({"ok": True, "sufficient": not missing, "eligible_for_assessment": not missing,
                      "semantic_assessment_required": True, "missing": missing, "stack_id": spec["id"]})


@app.post("/api/stack-builder/build", dependencies=[Depends(require_auth)])
def api_stack_builder_build(body: StackBuildBody) -> JSONResponse:
    import stack_builder
    from stack_builder_security import inspect

    root = project_root()
    inspect(body.spec)
    spec = stack_builder.normalize_spec(body.spec)
    missing = stack_builder.precheck(root, spec)
    if missing:
        return _no_store({"ok": False, "status": "needs_input", "missing": missing})
    selection = _skill_creator_selection_summary(root)
    if selection["errors"]:
        return _no_store({"ok": False, "error": "; ".join(selection["errors"])}, status_code=409)
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]

    def _run(stop: threading.Event) -> None:
        stack_builder.build_stack(root, body.spec, stop_event=stop, run_id=run_id)

    if not STACK_BUILDER_JOB.start(_run):
        return _no_store({"ok": False, "error": "A stack build is already running."}, status_code=409)
    RUNS.record({"action": "stack-builder-build", "ok": True, "value": spec["id"]})
    return _no_store({"ok": True, "queued": True, "run_id": run_id})


@app.post("/api/stack-builder/stop", dependencies=[Depends(require_auth)])
def api_stack_builder_stop() -> JSONResponse:
    return _no_store({"ok": STACK_BUILDER_JOB.stop(), "running": STACK_BUILDER_JOB.running()})



@app.get("/api/preflight/status", dependencies=[Depends(require_auth)])
def api_preflight_status() -> JSONResponse:
    root = project_root()
    try:
        from db_evidence import classify_input_db
        from doc_intake.discovery import discover
        from migration_context import load_context

        inventory = discover(root)
        doc_count = len(inventory.documents)
        processable_count = len(inventory.processable())
        db_report = classify_input_db(root)
        ctx = load_context(root)
        legacy_dir = root / "input" / "code"
        try:
            legacy_exists = legacy_dir.exists() and next(legacy_dir.iterdir(), None) is not None
        except OSError:
            legacy_exists = False
    except Exception as exc:  # noqa: BLE001
        return _no_store({"ok": False, "error": str(exc)}, status_code=500)

    return _no_store({
        "ok": True,
        "docs": {
            "count": doc_count,
            "processable": processable_count,
            "input_dir": str(inventory.input_dir),
            "ready": processable_count > 0,
            "intake_ready": _docs_ready(),
        },
        "db": {
            "has_evidence": len(db_report.files) > 0,
            "no_database_declared": db_report.no_database_declared,
            "file_count": len(db_report.files),
            "mode": db_report.engine_mode,
        },
        "legacy_code": {
            "path": "input/code",
            "exists": legacy_exists,
        },
        "context": {
            "exists": ctx is not None,
            "locked": ctx.is_locked if ctx else False,
            "strategy": ctx.strategy if ctx else "",
            "project_name": ctx.project_name if ctx else "",
            "viability_level": ctx.viability_level if ctx else "",
            "viability_details": _stored_viability_details(root),
        },
        "op": PREFLIGHT.op_status(),
        "analysis": _analysis_availability(root),
    })


def _intake_failure_message(result: Any) -> str:
    """Human-readable explanation of why the documentation cannot be migrated yet."""
    if result.errors:
        return "Documentation is not ready for migration: " + "; ".join(result.errors)
    details = result.viability_details()
    lines = [f"Documentation is not ready for migration ({details['level']}): {details['summary']}".rstrip(": ")]
    lines += [f"- {reason}" for reason in details["reasons"]]
    lines += [f"How to fix: {rec}" for rec in details["recommendations"]]
    return "\n".join(lines)


def _stored_viability_details(root: Path) -> Dict[str, Any]:
    """Reasons and recommendations of the last documentation validation (empty when none or viable)."""
    path = root / "pre-migration" / "documentation-index" / "viability-report.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or str(data.get("level") or "") in ("", "VIABLE"):
        return {}
    return {key: data.get(key) or ([] if key != "summary" else "") for key in ("level", "summary", "reasons", "recommendations", "requires_human_review")}


@app.get("/api/preflight/op-status", dependencies=[Depends(require_auth)])
def api_preflight_op_status() -> JSONResponse:
    return _no_store(PREFLIGHT.op_status())


@app.post("/api/preflight/run-intake", dependencies=[Depends(require_auth)])
async def api_preflight_run_intake(body: Optional[RunIntakeBody] = None) -> JSONResponse:
    force = (body or RunIntakeBody()).force
    root = project_root()

    def _fn():
        from doc_intake.pipeline import run_intake
        PREFLIGHT.set_progress("Validating documentation (1/2)...", 1)
        result = run_intake(
            root, force=force,
            progress_callback=lambda label, percent: PREFLIGHT.set_progress(f"Validation (1/2): {label}", 1 + percent * 59 // 100),
        )
        PREFLIGHT.last_intake = result
        ordering: Dict[str, Any] = {"skipped": True}
        viability = str(result.viability_level or "")
        if result.success and viability not in ("BLOCKED", "INSUFFICIENT", ""):
            try:
                from module_order import run_ordering
                engine = _engine()
                runner_overrides = engine.agent_runners_get()
                model_overrides = engine.agent_models_get()
                PREFLIGHT.set_progress("Ordering modules (2/2): waiting for analyst. Start remains disabled...", 60)

                def _ordering_log(line: str) -> None:
                    PREFLIGHT.add_message(line)

                def _ordering_progress(label: str, percent: int) -> None:
                    PREFLIGHT.set_progress(f"Ordering (2/2): {label}", 60 + percent * 39 // 100)

                ord_result = run_ordering(
                    project_root=root,
                    runner_overrides=runner_overrides,
                    model_overrides=model_overrides,
                    log_callback=_ordering_log,
                    progress_callback=_ordering_progress,
                )
                ordering = {
                    "success": ord_result.success,
                    "errors": ord_result.errors,
                    "output_path": str(ord_result.output_path) if ord_result.output_path else None,
                }
            except Exception as exc:  # noqa: BLE001
                ordering = {"success": False, "errors": [str(exc)]}
        if ordering.get("success") is False:
            raise ValueError("Documentation validated, but module ordering failed: " + "; ".join(ordering.get("errors") or ["unknown error"]))
        if not result.can_migrate:
            raise ValueError(_intake_failure_message(result))
        try:
            import stack_pre_migration
            pre_migration_plan = stack_pre_migration.write_plan(root, _engine()._project_config_data())
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"Documentation validated, but the stack pre-migration could not be planned: {exc}") from exc
        PREFLIGHT.add_message(stack_pre_migration.plan_summary(pre_migration_plan))
        return {
            "success": result.success,
            "can_migrate": result.can_migrate,
            "viability_level": result.viability_level,
            "errors": result.errors,
            "warnings": result.warnings,
            "was_cached": result.was_cached,
            "ordering": ordering,
            "stack_pre_migration": pre_migration_plan,
        }

    result = PREFLIGHT.submit("run-intake", _fn)
    RUNS.record({"action": "preflight-run-intake", "force": force, **result})
    return _no_store(result)



@app.post("/api/preflight/clone-git", dependencies=[Depends(require_auth)])
async def api_preflight_clone_git(request: Request) -> JSONResponse:
    """Clone a git repo once and auto-import the required input folders.

    Body: {url, branch}
    Git must contain ``code`` and ``db``. Documentation can be supplied locally.
    ``documentation_policy`` chooses ``keep`` or ``replace`` when both sources
    have documentation; omission rejects a conflict without changing inputs.
    URLs targeting localhost / private networks are rejected with 422 (anti-SSRF).
    """
    payload = await _read_json(request)
    url = str(payload.get("url") or "").strip()
    branch = str(payload.get("branch") or "main").strip()
    documentation_policy = payload.get("documentation_policy")
    if documentation_policy not in (None, "keep", "replace"):
        return _no_store({"ok": False, "error": "documentation_policy must be 'keep' or 'replace'."}, status_code=400)

    if not url:
        return _no_store({"ok": False, "error": "url is required"}, status_code=400)
    try:
        url = ensure_public_git_url(url)
    except UnsafeGitUrlError as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=422)

    engine = _engine()
    try:
        save_source_repo(project_root(), url, branch)
    except ValueError:
        pass  # remembering the value is best-effort; the clone itself validates the URL

    def _fn() -> Dict[str, Any]:
        imports = engine.import_inputs_from_git(
            url, branch, progress_callback=PREFLIGHT.set_progress,
            documentation_policy=documentation_policy,
        )
        return {"url": url, "branch": branch, "imports": imports}

    result = PREFLIGHT.submit("clone-git", _fn)
    RUNS.record({"action": "preflight-clone-git", "url": url, "branch": branch, **result})
    return _no_store(result)


@app.get("/api/preflight/branches", dependencies=[Depends(require_auth)])
async def api_preflight_branches(url: str = "") -> JSONResponse:
    if not url:
        return _no_store({"ok": False, "error": "url is required"}, status_code=400)
    try:
        url = ensure_public_git_url(url)
    except UnsafeGitUrlError as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=422)
    try:
        from input_importer import InputImportError, list_remote_branches  # noqa: PLC0415
        loop = asyncio.get_running_loop()
        branches = await loop.run_in_executor(None, list_remote_branches, url)
        return _no_store({"ok": True, "branches": branches})
    except InputImportError as exc:
        return _no_store({"ok": False, "error": str(exc)}, status_code=422)
    except Exception as exc:  # noqa: BLE001
        return _no_store({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/api/preflight/save-context", dependencies=[Depends(require_auth)])
async def api_preflight_save_context(body: Optional[SaveContextBody] = None) -> JSONResponse:
    overrides = (body or SaveContextBody()).model_dump(exclude_none=True)
    root = project_root()
    try:
        from migration_context import MigrationContext, context_from_intake, load_context, save_context
        intake = PREFLIGHT.last_intake
        if intake is not None and getattr(intake, "success", False):
            ctx = context_from_intake(intake, root)
        else:
            ctx = load_context(root) or MigrationContext()
        for field, v in overrides.items():
            setattr(ctx, field, str(v))
        save_context(ctx, root)
        RUNS.record({"action": "preflight-save-context", "ok": True})
        return _no_store({"ok": True, "context_hash": ctx.context_hash, "project_name": ctx.project_name, "strategy": ctx.strategy})
    except Exception as exc:  # noqa: BLE001
        return _no_store({"ok": False, "error": str(exc)}, status_code=500)


# ---------------------------------------------------------------------------
# Run control
# ---------------------------------------------------------------------------

@app.post("/api/start", dependencies=[Depends(require_auth)])
@_limiter.limit("10/minute")
async def api_start(request: Request, body: Optional[StartBody] = None) -> JSONResponse:  # noqa: ARG001
    body = body or StartBody()
    if RUNS.is_running():
        active = _engine().state_data()
        return _no_store({
            "ok": False,
            "returncode": 3,
            "error": f"Workspace already has an active run: {active.get('run_id', '')} phase={active.get('phase', '')}",
        })
    clash = _project_conflict()
    if clash is not None:
        return clash
    blocked = _start_blocked_reason()
    if blocked:
        return _no_store({"ok": False, "error": blocked}, status_code=409)
    _stamp_project()
    module = submodule = ""
    if body.use_selection:
        module = body.module
        submodule = body.submodule
    return _no_store(RUNS.start(module, submodule))


@app.post("/api/stop", dependencies=[Depends(require_auth)])
def api_stop() -> JSONResponse:
    return _no_store(RUNS.stop())


# ---------------------------------------------------------------------------
# Progression controls (next / auto / ask / stop / select) — parity with the CLI
# ---------------------------------------------------------------------------

@app.get("/api/start-target", dependencies=[Depends(require_auth)])
def api_start_target(module: str = "", submodule: str = "") -> JSONResponse:
    """Detection service: what Start would run now (resume / next / explicit).

    The dashboard consumes this so the "Start" action can resume automatically
    without any manual toggle. All logic lives in the core (``next_target``) so
    dashboard/API/CLI resolve the same target.
    """
    info = _engine().next_target(module.strip(), submodule.strip())
    info["is_running"] = RUNS.is_running()
    return _no_store(info)


@app.get("/api/progression/status", dependencies=[Depends(require_auth)])
def api_progression_status(run_id: str = "") -> JSONResponse:
    data = _engine().progression_status(run_id)
    data["is_running"] = RUNS.is_running()
    data["is_auto"] = RUNS.is_auto()
    return _no_store(data)


@app.get("/api/progression/pending-path", dependencies=[Depends(require_auth)])
def api_progression_pending_path() -> JSONResponse:
    pending = _engine().list_pending_submodules()
    return _no_store({
        "ok": True,
        "if_auto_chosen": pending,
        "estimated_submodules": len(pending),
        "reason": "Submodules Auto would run, in order.",
    })


@app.post("/api/progression/decide", dependencies=[Depends(require_auth)])
async def api_progression_decide(body: DecisionBody) -> JSONResponse:
    result = RUNS.run_decision(body.decision, body.module, body.submodule)
    return _no_store(result, status_code=200 if result.get("ok") else 400)


# ---------------------------------------------------------------------------
# Periodic log rotation
# ---------------------------------------------------------------------------

def _run_logrotate_once() -> None:
    config = Path("/app/logrotate.sem")
    if not config.exists():
        return
    try:
        subprocess.run(
            ["logrotate", "--state", "/tmp/sem-logrotate.status", str(config)],
            capture_output=True,
        )
    except Exception:
        pass


def _start_logrotate_scheduler() -> None:
    """Run logrotate every 24 h in a background daemon thread."""
    def _loop() -> None:
        while True:
            time.sleep(86400)
            _run_logrotate_once()

    _run_logrotate_once()
    t = threading.Thread(target=_loop, daemon=True, name="logrotate-scheduler")
    t.start()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _read_json(request: Request) -> Dict[str, Any]:
    try:
        loaded = json.loads((await request.body()).decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="FastAPI API + dashboard server for shift88")
    parser.add_argument("--port", type=int, default=int(_env_default("MG_DASHBOARD_PORT", str(DEFAULT_PORT))))
    parser.add_argument("--bind", default="")
    parser.add_argument("--allow-remote-bind", action="store_true")
    args, _unknown = parser.parse_known_args(argv)

    bind = args.bind or _env_default("MG_DASHBOARD_BIND", "0.0.0.0" if _mode() == "server" else "127.0.0.1")
    if _mode() != "server" and bind not in LOOPBACK_BINDS and not args.allow_remote_bind:
        print(f"dashboard: refusing non-loopback bind {bind!r}; pass --allow-remote-bind behind trusted controls", file=sys.stderr)
        return 2

    _start_logrotate_scheduler()
    print(f"shift88 API + dashboard listening on http://{bind}:{args.port}")
    print(f"Mode: {_mode()} workspace: {project_root()}")
    log_level = os.environ.get("MG_LOG_LEVEL", "debug").lower()
    uvicorn.run(app, host=bind, port=args.port, log_level=log_level, access_log=(log_level in ("debug", "info")))
    print("\nStopping server.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
