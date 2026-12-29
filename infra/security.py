"""Phase 7C defensive HTTP middleware: security headers, configurable rate limiting, and error handlers.

Zero new external dependencies (pure stdlib + Starlette/FastAPI ASGI).
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import defaultdict, deque
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from contracts.models import ApiErrorDetail

logger = logging.getLogger(__name__)

# Strict API CSP; Swagger/ReDoc UI paths receive a docs-compatible policy.
API_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"
DOCS_CSP = (
    "default-src 'self'; img-src 'self' data: https:; "
    "style-src 'self' 'unsafe-inline' https:; script-src 'self' 'unsafe-inline' https:; "
    "frame-ancestors 'none'"
)

_DOCS_PATHS = frozenset({"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"})
_PUBLIC_CACHEABLE_PATHS = frozenset({"/api/health"})


def _default_reason_code(status_code: int) -> str:
    return {
        400: "BAD_REQUEST",
        401: "AUTHENTICATION_REQUIRED",
        403: "FORBIDDEN",
        404: "NOT_FOUND",
        409: "CONFLICT",
        422: "VALIDATION_ERROR",
        429: "RATE_LIMIT_EXCEEDED",
        503: "SERVICE_UNAVAILABLE",
    }.get(status_code, "HTTP_ERROR")


def _normalize_detail(status_code: int, detail: Any) -> dict[str, Any]:
    if isinstance(detail, dict) and "message" in detail:
        return ApiErrorDetail(
            message=str(detail["message"]),
            reason_codes=[str(c) for c in (detail.get("reason_codes") or [_default_reason_code(status_code)])],
            requires_regeneration=bool(detail.get("requires_regeneration", False)),
        ).model_dump()
    if isinstance(detail, str):
        return ApiErrorDetail(
            message=detail,
            reason_codes=[_default_reason_code(status_code)],
            requires_regeneration=False,
        ).model_dump()
    return ApiErrorDetail(
        message="The requested operation could not be completed.",
        reason_codes=[_default_reason_code(status_code)],
        requires_regeneration=False,
    ).model_dump()


class SecurityHeadersMiddleware:
    """Attach defensive HTTP security headers and no-store cache control to API responses."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                raw_headers = list(message.get("headers", []))
                existing_keys = {k.lower() for k, _ in raw_headers}

                def _set(name: str, value: str) -> None:
                    if name.lower().encode("latin-1") not in existing_keys:
                        raw_headers.append((name.lower().encode("latin-1"), value.encode("latin-1")))

                _set("X-Content-Type-Options", "nosniff")
                _set("X-Frame-Options", "DENY")
                _set("Referrer-Policy", "strict-origin-when-cross-origin")
                _set("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
                _set("Content-Security-Policy", DOCS_CSP if path in _DOCS_PATHS else API_CSP)
                if path.startswith("/api/") and path not in _PUBLIC_CACHEABLE_PATHS:
                    _set("Cache-Control", "no-store")
                    _set("Pragma", "no-cache")

                message["headers"] = raw_headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


class RateLimitMiddleware:
    """Configurable thread-safe sliding-window rate limiter returning standardized HTTP 429."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        enabled: bool = True,
        window_seconds: int = 60,
        default_limit: int = 300,
        write_limit: int = 60,
        auth_limit: int = 60,
        trust_proxy_headers: bool = False,
    ) -> None:
        self.app = app
        self.enabled = enabled
        self.window_seconds = max(1, int(window_seconds))
        self.default_limit = max(1, int(default_limit))
        self.write_limit = max(1, int(write_limit))
        self.auth_limit = max(1, int(auth_limit))
        self.trust_proxy_headers = trust_proxy_headers
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, str], deque[float]] = defaultdict(deque)

    def _client_key(self, scope: Scope) -> str:
        if self.trust_proxy_headers:
            for k, v in scope.get("headers", []):
                if k.lower() == b"x-forwarded-for":
                    first = v.decode("latin-1").split(",", 1)[0].strip()
                    if first:
                        return first
        client = scope.get("client")
        return client[0] if client else "unknown"

    def _bucket_and_limit(self, method: str, path: str) -> tuple[str, int] | None:
        if path in _PUBLIC_CACHEABLE_PATHS or path in _DOCS_PATHS:
            return None
        if method in {"POST", "PUT", "PATCH", "DELETE"}:
            return "write", self.write_limit
        if path in {"/api/auth/config", "/api/me"}:
            return "auth", self.auth_limit
        if path.startswith("/api/"):
            return "read", self.default_limit
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self.enabled or scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET").upper()
        path = scope.get("path", "")
        target = self._bucket_and_limit(method, path)
        if target is None:
            await self.app(scope, receive, send)
            return

        bucket_name, limit = target
        key = (self._client_key(scope), bucket_name)
        now = time.monotonic()
        cutoff = now - self.window_seconds

        with self._lock:
            dq = self._buckets[key]
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= limit:
                retry_after = max(1, int(self.window_seconds - (now - dq[0])) + 1)
                body = json.dumps(
                    {
                        "detail": ApiErrorDetail(
                            message="Too many requests. Please wait before retrying.",
                            reason_codes=["RATE_LIMIT_EXCEEDED"],
                            requires_regeneration=False,
                        ).model_dump()
                    }
                ).encode("utf-8")
                await send(
                    {
                        "type": "http.response.start",
                        "status": 429,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"retry-after", str(retry_after).encode("latin-1")),
                            (b"x-content-type-options", b"nosniff"),
                            (b"x-frame-options", b"DENY"),
                            (b"referrer-policy", b"strict-origin-when-cross-origin"),
                            (b"cache-control", b"no-store"),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
            dq.append(now)

        await self.app(scope, receive, send)


def install_error_handlers(app: FastAPI) -> None:
    """Standardize error envelopes and prevent leaking tracebacks, SQL, or secrets."""

    @app.exception_handler(HTTPException)
    async def _http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": _normalize_detail(exc.status_code, exc.detail)},
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_exception_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        # Build safe human-readable field errors without echoing raw submitted values/secrets.
        parts: list[str] = []
        for err in exc.errors()[:10]:
            loc = ".".join(str(x) for x in err.get("loc", []) if x != "body")
            msg = str(err.get("msg", "invalid value"))
            parts.append(f"{loc}: {msg}" if loc else msg)
        summary = "; ".join(parts) if parts else "Request validation failed."
        return JSONResponse(
            status_code=422,
            content={
                "detail": ApiErrorDetail(
                    message=summary,
                    reason_codes=["VALIDATION_ERROR"],
                    requires_regeneration=False,
                ).model_dump()
            },
        )

    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled API error: %s", type(exc).__name__)
        return JSONResponse(
            status_code=500,
            content={
                "detail": ApiErrorDetail(
                    message="An unexpected internal error occurred.",
                    reason_codes=["INTERNAL_ERROR"],
                    requires_regeneration=False,
                ).model_dump()
            },
        )
