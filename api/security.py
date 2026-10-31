"""HTTP hardening helpers for the shift88 dashboard API (OWASP A05).

Provides:
  - ``SecurityHeadersMiddleware``: pure ASGI middleware that adds security
    headers to every HTTP response (including streaming/SSE responses and
    responses produced by other middlewares such as the auth gate).
  - ``resolve_allowed_origins``: parses ``MG_ALLOWED_ORIGINS`` into the list
    consumed by Starlette's ``CORSMiddleware``.
  - ``add_security_middlewares``: registers CORS + security headers on an app
    in the correct order (security headers outermost).

This module has no side effects on import and does not log; the caller
decides how to report misconfiguration.
"""
from __future__ import annotations

from typing import Iterable, List, Optional

from starlette.datastructures import MutableHeaders
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none';"
)
HSTS_VALUE = "max-age=31536000; includeSubDomains"

# Swagger/OpenAPI UIs need inline scripts/styles from a CDN, so CSP is skipped
# for them (only reachable when MG_SWAGGER=1).
CSP_EXEMPT_PATHS: frozenset[str] = frozenset({"/docs", "/redoc", "/docs/oauth2-redirect", "/openapi.json"})

CORS_ALLOWED_METHODS = ["GET", "POST"]
CORS_ALLOWED_HEADERS = ["Authorization", "Content-Type"]

_STATIC_HEADERS = (
    ("X-Frame-Options", "DENY"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "strict-origin-when-cross-origin"),
)


def _is_https(scope: Scope) -> bool:
    if scope.get("scheme") == "https":
        return True
    for name, value in scope.get("headers") or []:
        if name == b"x-forwarded-proto":
            return value.decode("latin-1").split(",")[0].strip().lower() == "https"
    return False


class SecurityHeadersMiddleware:
    """Add OWASP-recommended security headers to every HTTP response.

    Headers already set by the application are left untouched. HSTS is only
    emitted when the request was served over HTTPS (browsers ignore it over
    plain HTTP anyway).
    """

    def __init__(
        self,
        app: ASGIApp,
        csp: str = CONTENT_SECURITY_POLICY,
        csp_exempt_paths: Iterable[str] = CSP_EXEMPT_PATHS,
    ) -> None:
        self.app = app
        self.csp = csp
        self.csp_exempt_paths = frozenset(csp_exempt_paths)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        add_csp = scope.get("path", "") not in self.csp_exempt_paths
        add_hsts = _is_https(scope)

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in _STATIC_HEADERS:
                    headers.setdefault(name, value)
                if add_csp:
                    headers.setdefault("Content-Security-Policy", self.csp)
                if add_hsts:
                    headers.setdefault("Strict-Transport-Security", HSTS_VALUE)
            await send(message)

        await self.app(scope, receive, send_with_headers)


def resolve_allowed_origins(raw: Optional[str], in_container: bool) -> List[str]:
    """Parse the comma-separated ``MG_ALLOWED_ORIGINS`` value.

    Args:
        raw: Raw env value (``None`` or blank when unset).
        in_container: True when running in container/server mode.

    Returns:
        The list of allowed origins. When unset: ``["*"]`` in local mode and
        ``[]`` (no cross-origin access; same-origin dashboard keeps working)
        in container mode.
    """
    origins = [item.strip().rstrip("/") for item in str(raw or "").split(",") if item.strip()]
    if origins:
        return origins
    if in_container:
        return []
    return ["*"]


def add_security_middlewares(app: ASGIApp, allowed_origins: List[str]) -> None:
    """Register CORS and security-header middlewares on a Starlette/FastAPI app.

    Starlette wraps the last-added middleware outermost, so call this AFTER
    any other middleware (auth gate, rate limiter): responses produced by
    those inner layers (401, 429, CORS preflights) then also carry the
    security headers.

    Args:
        app: The FastAPI/Starlette application.
        allowed_origins: Output of ``resolve_allowed_origins``.

    Returns:
        None.
    """
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=False,
        allow_methods=CORS_ALLOWED_METHODS,
        allow_headers=CORS_ALLOWED_HEADERS,
    )
    app.add_middleware(SecurityHeadersMiddleware)
