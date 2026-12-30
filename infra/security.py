"""Phase 7C / Batch 3 defensive HTTP middleware: security headers (incl. HSTS),
bounded sliding-window rate limiting, streaming request-size limits, and safe error envelopes.

Zero new external dependencies (pure stdlib + Starlette/FastAPI ASGI).
"""
from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Callable
import json
import logging
import math
import threading
import time
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from contracts.models import ApiErrorDetail

logger = logging.getLogger(__name__)

# Strict API CSP; Swagger/ReDoc UI paths receive a docs-compatible policy when enabled.
API_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"
DOCS_CSP = (
    "default-src 'self'; img-src 'self' data: https:; "
    "style-src 'self' 'unsafe-inline' https:; script-src 'self' 'unsafe-inline' https:; "
    "frame-ancestors 'none'"
)

_DOCS_PATHS = frozenset({"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"})
_PUBLIC_LIVENESS_PATHS = frozenset({"/api/health"})
_HSTS_ALLOWED_ENVS = frozenset({"staging", "production"})
DEFAULT_MAX_REQUEST_BODY_BYTES = 1_048_576


class PayloadTooLargeError(Exception):
    """Raised when a streaming/chunked request body exceeds max_request_body_bytes."""


def _default_reason_code(status_code: int) -> str:
    return {
        400: "BAD_REQUEST",
        401: "AUTHENTICATION_REQUIRED",
        403: "FORBIDDEN",
        404: "NOT_FOUND",
        409: "CONFLICT",
        413: "PAYLOAD_TOO_LARGE",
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


def _is_trusted_proxy_client(
    scope: Scope,
    trust_proxy_headers: bool,
    trusted_proxy_ips: frozenset[str] | None,
) -> bool:
    if not trust_proxy_headers:
        return False
    if trusted_proxy_ips is None:
        return True
    client = scope.get("client")
    peer_ip = str(client[0]).strip() if client and client[0] else ""
    return peer_ip in trusted_proxy_ips


def _request_is_https(
    scope: Scope,
    trust_proxy_headers: bool,
    trusted_proxy_ips: frozenset[str] | None,
) -> bool:
    if str(scope.get("scheme") or "").strip().lower() == "https":
        return True
    if not _is_trusted_proxy_client(scope, trust_proxy_headers, trusted_proxy_ips):
        return False
    for k, v in scope.get("headers", []):
        if k.lower() == b"x-forwarded-proto":
            proto = v.decode("latin-1").split(",", 1)[0].strip().lower()
            return proto == "https"
    return False


async def _send_json_error(
    send: Send,
    status_code: int,
    message: str,
    *,
    extra_headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    body = json.dumps({"detail": _normalize_detail(status_code, message)}).encode("utf-8")
    headers: list[tuple[bytes, bytes]] = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("latin-1")),
        (b"cache-control", b"no-store"),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    await send({"type": "http.response.start", "status": status_code, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class SecurityHeadersMiddleware:
    """Attach defensive HTTP security headers, HSTS on production/staging HTTPS, and cache control."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        app_env: str = "development",
        docs_enabled: bool = True,
        hsts_enabled: bool = True,
        hsts_max_age_seconds: int = 31_536_000,
        hsts_include_subdomains: bool = False,
        trust_proxy_headers: bool = False,
        trusted_proxy_ips: frozenset[str] | None = None,
    ) -> None:
        self.app = app
        self.app_env = app_env.strip().lower()
        self.docs_enabled = docs_enabled
        self.hsts_enabled = hsts_enabled
        self.hsts_max_age_seconds = max(0, int(hsts_max_age_seconds))
        self.hsts_include_subdomains = hsts_include_subdomains
        self.trust_proxy_headers = trust_proxy_headers
        self.trusted_proxy_ips = trusted_proxy_ips

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        emit_hsts = (
            self.hsts_enabled
            and self.app_env in _HSTS_ALLOWED_ENVS
            and _request_is_https(scope, self.trust_proxy_headers, self.trusted_proxy_ips)
        )
        hsts_value = (
            f"max-age={self.hsts_max_age_seconds}; includeSubDomains"
            if self.hsts_include_subdomains
            else f"max-age={self.hsts_max_age_seconds}"
        )

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                raw_headers = list(message.get("headers", []))
                existing_keys = {k.lower() for k, _ in raw_headers}

                def _set(name: str, value: str) -> None:
                    key_b = name.lower().encode("latin-1")
                    if key_b not in existing_keys:
                        raw_headers.append((key_b, value.encode("latin-1")))
                        existing_keys.add(key_b)

                _set("X-Content-Type-Options", "nosniff")
                _set("X-Frame-Options", "DENY")
                _set("Referrer-Policy", "strict-origin-when-cross-origin")
                _set("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
                use_docs_csp = self.docs_enabled and path in _DOCS_PATHS
                _set("Content-Security-Policy", DOCS_CSP if use_docs_csp else API_CSP)
                if path.startswith("/api/") and path not in _PUBLIC_LIVENESS_PATHS:
                    _set("Cache-Control", "no-store")
                    _set("Pragma", "no-cache")
                if emit_hsts:
                    _set("Strict-Transport-Security", hsts_value)

                message["headers"] = raw_headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


class RequestBodyLimitMiddleware:
    """Enforce a hard byte limit on HTTP request bodies across Content-Length & chunked streams.

    Never buffers raw payloads in middleware memory and never logs request bodies.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_bytes: int = DEFAULT_MAX_REQUEST_BODY_BYTES,
    ) -> None:
        self.app = app
        self.max_bytes = max(1, int(max_bytes))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        cl_values = [
            v.decode("latin-1").strip()
            for k, v in scope.get("headers", [])
            if k.lower() == b"content-length"
        ]
        if cl_values:
            if len(set(cl_values)) > 1:
                await _send_json_error(send, 400, "Conflicting Content-Length headers.")
                return
            raw_len = cl_values[0]
            if not raw_len.isdigit():
                await _send_json_error(send, 400, "Invalid Content-Length header.")
                return
            if int(raw_len) > self.max_bytes:
                await _send_json_error(send, 413, "Request body exceeds maximum allowed size.")
                return

        total_bytes = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal total_bytes
            message = await receive()
            if message.get("type") == "http.request":
                chunk = message.get("body", b"")
                total_bytes += len(chunk)
                if total_bytes > self.max_bytes:
                    raise PayloadTooLargeError("Request body exceeds maximum allowed size.")
            return message

        async def wrapped_send(message: Message) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, wrapped_send)
        except PayloadTooLargeError:
            if not response_started:
                await _send_json_error(send, 413, "Request body exceeds maximum allowed size.")


class RateLimitMiddleware:
    """Thread-safe bounded sliding-window rate limiter with stale-bucket eviction."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        enabled: bool = True,
        window_seconds: int = 60,
        default_limit: int = 300,
        write_limit: int = 60,
        auth_limit: int = 60,
        readiness_limit: int = 60,
        max_buckets: int = 10_000,
        trust_proxy_headers: bool = False,
        trusted_proxy_ips: frozenset[str] | None = None,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.app = app
        self.enabled = enabled
        self.window_seconds = max(1, int(window_seconds))
        self.default_limit = max(1, int(default_limit))
        self.write_limit = max(1, int(write_limit))
        self.auth_limit = max(1, int(auth_limit))
        self.readiness_limit = max(1, int(readiness_limit))
        self.max_buckets = max(1, int(max_buckets))
        self.trust_proxy_headers = trust_proxy_headers
        self.trusted_proxy_ips = trusted_proxy_ips
        self._time_fn = time_fn
        self._lock = threading.Lock()
        # Ordered chronologically by most recent allowed timestamp (dq[-1]) so front keys expire first.
        self._buckets: OrderedDict[tuple[str, str], deque[float]] = OrderedDict()
        # Separate bounded overflow buckets (at most 1 per bucket_name) so active clients never get evicted.
        self._overflow: dict[str, deque[float]] = {}

    def _client_key(self, scope: Scope) -> str:
        if _is_trusted_proxy_client(scope, self.trust_proxy_headers, self.trusted_proxy_ips):
            for k, v in scope.get("headers", []):
                if k.lower() == b"x-forwarded-for":
                    first = v.decode("latin-1").split(",", 1)[0].strip()
                    if first:
                        return first[:128]
        client = scope.get("client")
        return str(client[0])[:128] if client and client[0] else "unknown"

    def _bucket_and_limit(self, method: str, path: str) -> tuple[str, int] | None:
        if path in _PUBLIC_LIVENESS_PATHS or path in _DOCS_PATHS:
            return None
        if path == "/api/ready":
            return "ready", self.readiness_limit
        if method in {"POST", "PUT", "PATCH", "DELETE"}:
            return "write", self.write_limit
        if path in {"/api/auth/config", "/api/me"}:
            return "auth", self.auth_limit
        if path.startswith("/api/"):
            return "read", self.default_limit
        return None

    def _evict_expired_locked(self, cutoff: float) -> int:
        evicted = 0
        while self._buckets:
            oldest_key, oldest_dq = next(iter(self._buckets.items()))
            if not oldest_dq or oldest_dq[-1] <= cutoff:
                self._buckets.popitem(last=False)
                evicted += 1
            else:
                break
        expired_overflow = [bname for bname, odq in self._overflow.items() if not odq or odq[-1] <= cutoff]
        for bname in expired_overflow:
            del self._overflow[bname]
            evicted += 1
        return evicted

    def bucket_count(self) -> int:
        with self._lock:
            return len(self._buckets) + len(self._overflow)

    def evict_expired(self) -> int:
        cutoff = self._time_fn() - self.window_seconds
        with self._lock:
            return self._evict_expired_locked(cutoff)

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
        now = self._time_fn()
        cutoff = now - self.window_seconds

        retry_after: int | None = None
        with self._lock:
            self._evict_expired_locked(cutoff)
            if key in self._buckets:
                dq = self._buckets[key]
                is_overflow = False
            elif len(self._buckets) < self.max_buckets:
                dq = deque()
                self._buckets[key] = dq
                is_overflow = False
            else:
                # Never evict active unexpired per-client buckets (prevents flood-based limit reset).
                dq = self._overflow.setdefault(bucket_name, deque())
                is_overflow = True

            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= limit:
                remaining = (dq[0] + self.window_seconds) - now
                retry_after = max(1, int(math.ceil(remaining)))
            else:
                dq.append(now)
                if not is_overflow:
                    self._buckets.move_to_end(key)

        if retry_after is not None:
            await _send_json_error(
                send,
                429,
                "Too many requests. Please wait before retrying.",
                extra_headers=[(b"retry-after", str(retry_after).encode("latin-1"))],
            )
            return

        await self.app(scope, receive, send)


def install_error_handlers(app: FastAPI) -> None:
    """Standardize error envelopes and prevent leaking tracebacks, SQL, or secrets."""

    @app.exception_handler(PayloadTooLargeError)
    async def _payload_too_large_handler(_request: Request, _exc: PayloadTooLargeError) -> JSONResponse:
        return JSONResponse(
            status_code=413,
            content={"detail": _normalize_detail(413, "Request body exceeds maximum allowed size.")},
        )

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
