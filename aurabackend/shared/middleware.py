"""
AURA Middleware
================
Reusable ASGI middleware for every microservice:
  • Request-ID tracking (X-Request-ID header)
  • Structured request/response logging
  • Centralized exception → JSON error response mapping

Usage:
    These are applied automatically by ``shared.service_factory.create_service()``.
"""

from __future__ import annotations

import hmac
import json
import time
import uuid
from typing import Callable

from fastapi import FastAPI, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware

from shared.exceptions import AuraError
from shared.logging_config import bind_request_id, get_logger, reset_request_id
from shared.public_routes import is_declared_public

logger = get_logger("aura.middleware")


# ── Request-ID Middleware ────────────────────────────────────────────────

class RequestIDMiddleware(BaseHTTPMiddleware):
    """
    Injects a unique ``X-Request-ID`` header into every request/response.
    If the client sends one, it is reused; otherwise a new UUID is generated.
    """

    async def dispatch(self, request: Request, call_next: Callable):
        request_id = request.headers.get("X-Request-ID", str(uuid.uuid4()))
        request.state.request_id = request_id

        token = bind_request_id(request_id)
        try:
            response = await call_next(request)
        finally:
            reset_request_id(token)
        response.headers["X-Request-ID"] = request_id
        return response


# ── Request Logging Middleware ───────────────────────────────────────────

class RequestLoggingMiddleware(BaseHTTPMiddleware):
    """Logs method, path, status code, and duration for every request."""

    async def dispatch(self, request: Request, call_next: Callable):
        start = time.perf_counter()
        response = await call_next(request)
        duration_ms = (time.perf_counter() - start) * 1000

        # Skip noisy health checks from logs
        if request.url.path not in ("/health", "/healthz", "/ready"):
            request_id = getattr(request.state, "request_id", "-")
            logger.info(
                # ASCII arrow only — Windows local runs default stdout to
                # cp1252 which can't encode → and turns request logging
                # into a UnicodeEncodeError per request. Linux CI is
                # UTF-8 either way.
                "%s %s -> %s (%.1f ms) [%s]",
                request.method,
                request.url.path,
                response.status_code,
                duration_ms,
                request_id,
            )
        return response


class AuditLogMiddleware(BaseHTTPMiddleware):
    """TRAIGA: append every request to the immutable audit log.

    Health/metrics paths are skipped — they're noise and would dwarf the
    real prompt records, defeating retention math. Authentication paths
    (token issue/exchange) are kept since TRAIGA wants identity events.
    """

    # /uasr/metrics: the gateway asks UASR for it every five seconds, 2.4 GB of trail in a year.
    _SKIP = {"/health", "/healthz", "/ready", "/metrics", "/uasr/metrics"}

    async def dispatch(self, request: Request, call_next: Callable):
        try:
            response = await call_next(request)
        except Exception:
            # BUG-412: an unhandled exception is re-raised through here and only turned
            # into a 500 by the outermost handler, so this request -- the kind an audit
            # trail most needs -- was never recorded. Record it as a 500, then re-raise.
            if request.url.path not in self._SKIP:
                await self._record(request, 500)
            raise
        # BUG-413: a throttled request did nothing and is unbounded in number; giving
        # each one a locked, fsync'd audit record let a flood fill the audit volume.
        # The limiter logs it instead.
        if request.url.path not in self._SKIP and response.status_code != 429:
            await self._record(request, response.status_code)
        return response

    async def _record(self, request: Request, status_code: int) -> None:
        try:
            from shared.audit_log import AUDIT_ENABLED, audit_request
            if AUDIT_ENABLED:
                user = ""
                # JWTAuthMiddleware stashes the decoded token on ``state.user``
                # (BUG-206: this used to read ``state.principal``, which nothing
                # sets, so every audit entry had an empty user).
                principal = getattr(request.state, "user", None)
                if isinstance(principal, dict):
                    user = principal.get("sub", "") or principal.get("email", "")
                # BUG-315: the append takes a lock, writes and fsyncs. Done inline it
                # stalled the one event loop -- every other request, SSE stream and
                # background task -- for the length of each fsync. It is still awaited,
                # so the record is on disk before the response is returned.
                import asyncio

                await asyncio.to_thread(
                    audit_request,
                    method=request.method,
                    path=request.url.path,
                    status=status_code,
                    request_id=getattr(request.state, "request_id", ""),
                    user=user,
                )
        except Exception as exc:
            logger.warning("audit middleware failed (non-fatal): %s", exc)


# ── API Key Authentication Middleware ────────────────────────────────

# Paths that never require authentication
_PUBLIC_PATHS = {
    "/health", "/healthz", "/ready", "/docs", "/openapi.json", "/redoc",
    "/api/v1/auth/token", "/api/v1/auth/register",
    # External cryptographic verification (S19 TRAIGA federation): a
    # third-party auditor's tooling verifies AURA's ED25519 signatures and
    # RFC 6962 Merkle inclusion without an AURA login -- that is the whole
    # point of a public JWKS/signed-tree-head surface. Each route handler
    # was already coded and commented as intentionally unauthenticated
    # (counterfactual.py's jwks()); this allowlist just never caught up,
    # so the global auth gate silently defeated the feature on every
    # deployment with auth correctly armed. Root-caused live, 2026-08-31,
    # docs/BUG_REGISTRY.md BUG-005.
    "/api/v1/counterfactual/jwks",
    "/api/v1/counterfactual/audit/sth",
    # OIDC SSO login flow (BUG-037): every one of these routes is reached by
    # a browser that has no AURA JWT yet -- oidc_login() redirects to the
    # IdP before login, oidc_callback() is hit by the IdP's redirect with
    # only a fresh SSO state cookie, oidc_exchange() is the very call that
    # mints the caller's first AURA token, and oidc_status() is polled by
    # the login page to decide whether to show an SSO button. Each handler
    # was already coded as intentionally unauthenticated; this allowlist
    # never caught up, so SSO was unreachable on any deployment with JWT
    # auth armed (the mandatory production config) -- same class of gap as
    # BUG-005/BUG-017.
    "/api/v1/auth/oidc/status",
    "/api/v1/auth/oidc/login",
    "/api/v1/auth/oidc/callback",
    "/api/v1/auth/oidc/exchange",
}

# Public path PREFIXES -- for the one public route _PUBLIC_PATHS' exact-
# match set structurally cannot express (/audit/inclusion/{proof_hash} is
# parameterized). Kept separate and deliberately minimal: a prefix match is
# a wider net than an exact one, so this is not a shortcut for "exact paths
# are inconvenient" -- every entry here must be a single, deliberately-
# public, read-only verification route.
_PUBLIC_PATH_PREFIXES = (
    "/api/v1/counterfactual/audit/inclusion/",
    # BUG-016/BUG-017 (docs/BUG_REGISTRY.md): the inbound-hooks public
    # trigger is meant to be gated only by its own optional per-hook HMAC
    # secret (checked in inbound_hooks.py's fire_hook), not an AURA
    # Bearer token -- external systems firing this hook have no AURA
    # login. This allowlist never caught up, so JWTAuthMiddleware 401'd
    # every caller before the HMAC check ever ran, making the feature
    # unreachable on any deployment with JWT auth armed (the production
    # default).
    "/api/v1/hooks/fire/",
)


def _is_public_path(path: str) -> bool:
    return path in _PUBLIC_PATHS or path.startswith(_PUBLIC_PATH_PREFIXES)


def _needs_no_login(request: Request) -> bool:
    """Public by the lists above, or by the handler's own ``@public_route``.

    New public routes are declared on the handler (shared/public_routes.py); the
    lists above remain for paths that have no handler of ours (docs, health) and
    for the routes that were public before the decorator existed.
    """
    path = request.url.path
    return _is_public_path(path) or is_declared_public(request.app, request.method, path)

# The credential endpoints. Unauthenticated by necessity — you cannot present a
# token to the endpoint that mints it — which is exactly why they must NOT
# inherit _PUBLIC_PATHS' rate-limit exemption: that set answers "does this need
# an API key?", a different question from "does this need throttling?". Left
# conflated, /auth/token accepted unlimited password guesses and /auth/register
# unlimited account creation from a single IP.
_AUTH_PATHS = {
    "/api/v1/auth/token", "/api/v1/auth/register",
    # oidc_callback and oidc_exchange both mint a real AURA credential
    # (a handoff code / a JWT respectively) from caller-supplied input, the
    # same class of endpoint /auth/token is -- excluded from the rate-limit
    # exemption below so they're throttled like any other credential mint,
    # not treated as free infrastructure traffic. oidc_status mints nothing
    # and stays exempt; oidc_login is throttled too (see below).
    "/api/v1/auth/oidc/callback", "/api/v1/auth/oidc/exchange",
}

# Infrastructure paths that genuinely need no throttling: liveness probes get
# polled hard by orchestrators, and the docs are static.
# BUG-453: oidc_login mints no credential but stores a PKCE state per call, so
# leaving it exempt let one unauthenticated client grow that store without limit.
# It takes the general per-IP bucket, not the auth one, so SSO sign-ins do not
# spend the password-guess allowance.
_RATE_LIMIT_EXEMPT_PATHS = _PUBLIC_PATHS - _AUTH_PATHS - {"/api/v1/auth/oidc/login"}


class APIKeyMiddleware(BaseHTTPMiddleware):
    """Opt-in API key gate.

    When ``api_key`` is set (non-empty), every request must include::

        X-API-Key: <the-configured-key>

    Health and OpenAPI doc endpoints are always public.
    """

    def __init__(self, app, api_key: str) -> None:
        super().__init__(app)
        self._api_key = api_key

    async def dispatch(self, request: Request, call_next: Callable):
        # Always allow public paths
        if _needs_no_login(request):
            return await call_next(request)

        # Allow CORS preflight
        if request.method == "OPTIONS":
            return await call_next(request)

        supplied = request.headers.get("X-API-Key", "")
        # Compared as bytes (BUG-308): compare_digest raises TypeError on a str with a
        # non-ASCII character, which turned a bad key into a 500 and skipped the
        # rejection log line. Starlette decodes headers as latin-1, so encoding back
        # the same way recovers exactly the bytes the client sent.
        if not hmac.compare_digest(
            supplied.encode("latin-1", "replace"), self._api_key.encode("utf-8"),
        ):
            logger.warning(
                "API key rejected for %s %s (from %s)",
                request.method,
                request.url.path,
                request.client.host if request.client else "unknown",
            )
            return JSONResponse(
                status_code=401,
                content={"error": "UNAUTHORIZED", "message": "Invalid or missing API key"},
            )

        return await call_next(request)



# ── JWT Authentication Middleware ──────────────────────────────────────

class JWTAuthMiddleware(BaseHTTPMiddleware):
    """Opt-in Bearer-token gate.

    When enabled, every request (except public paths and OPTIONS) must
    include a valid ``Authorization: Bearer <jwt>`` header.  The decoded
    payload is stashed on ``request.state.user`` for downstream handlers.
    """

    async def dispatch(self, request: Request, call_next: Callable):
        if _needs_no_login(request) or request.method == "OPTIONS":
            return await call_next(request)

        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return JSONResponse(
                status_code=401,
                content={"error": "AUTHENTICATION_REQUIRED", "message": "Bearer token required"},
            )

        token = auth_header[7:]  # strip "Bearer "
        try:
            from shared.auth import decode_access_token
            payload = decode_access_token(token)
        except Exception as exc:
            logger.warning(
                "JWT rejected for %s %s: %s",
                request.method, request.url.path, exc,
            )
            # Sec-2 #25: don't leak token-validation internals (which
            # claim failed, signature vs expiry vs audience) to an
            # unauthenticated caller. Generic message; full reason
            # already logged above.
            return JSONResponse(
                status_code=401,
                content={"error": "AUTHENTICATION_REQUIRED", "message": "Authentication required"},
            )

        request.state.user = payload
        return await call_next(request)


# ── Rate Limiting Middleware ────────────────────────────────────────────

class RateLimitMiddleware(BaseHTTPMiddleware):
    """Sliding-window rate limiter with pluggable backend.

    Delegates to a ``RateLimitBackend`` (in-memory or Redis).
    When no backend is provided, falls back to in-memory.

    Parameters
    ----------
    requests_per_window : int
        Maximum requests allowed per window (default 100).
    window_seconds : int
        Sliding window duration in seconds (default 60).
    backend : RateLimitBackend | None
        Storage backend.  ``None`` = auto-create ``InMemoryBackend``.
    """

    def __init__(
        self,
        app,
        requests_per_window: int = 100,
        window_seconds: int = 60,
        exempt_path_prefixes: tuple[str, ...] = ("/stream/",),
        backend=None,
        trust_forwarded_for: bool | None = None,
        auth_requests_per_window: int | None = None,
        auth_window_seconds: int | None = None,
    ) -> None:
        super().__init__(app)
        self._max_requests = requests_per_window
        self._window = window_seconds
        self._exempt_prefixes = exempt_path_prefixes

        # Stricter bucket for the credential endpoints (see _AUTH_PATHS). None
        # falls back to the global setting, mirroring trust_forwarded_for below
        # so tests can override without touching env vars.
        if auth_requests_per_window is None or auth_window_seconds is None:
            try:
                from shared.config import settings
                if auth_requests_per_window is None:
                    auth_requests_per_window = int(settings.auth_rate_limit_requests)
                if auth_window_seconds is None:
                    auth_window_seconds = int(settings.auth_rate_limit_window_seconds)
            except (ImportError, AttributeError):
                auth_requests_per_window = auth_requests_per_window or 10
                auth_window_seconds = auth_window_seconds or 60
        self._auth_max_requests = auth_requests_per_window
        self._auth_window = auth_window_seconds

        if backend is None:
            from shared.rate_limit import InMemoryBackend
            backend = InMemoryBackend()
        self._backend = backend

        # Sec-4: X-Forwarded-For is spoofable by any client. Honour it
        # only when explicitly opted in via AURA_TRUST_FORWARDED_FOR=true,
        # which the operator should set only when the service runs
        # behind a known reverse proxy that overwrites the header. None
        # at construction time falls back to the global setting so
        # tests can override the flag without monkey-patching env vars.
        # Sec-4.1: narrow except to (ImportError, AttributeError) so a
        # production-config ValueError raised by config field-validators
        # propagates instead of being silently swallowed into a fail-
        # closed default. ValueErrors here mean the operator botched the
        # config and should hear about it loudly at startup.
        if trust_forwarded_for is None:
            try:
                from shared.config import settings
                trust_forwarded_for = bool(settings.trust_forwarded_for)
            except (ImportError, AttributeError):
                trust_forwarded_for = False
        self._trust_forwarded_for = trust_forwarded_for

    def _client_ip(self, request: Request) -> str:
        if self._trust_forwarded_for:
            forwarded = request.headers.get("X-Forwarded-For")
            if forwarded:
                # BUG-116: taking the LEFT-most entry trusted whatever the
                # client itself put there -- standard reverse-proxy behavior
                # (e.g. nginx's common `proxy_set_header X-Forwarded-For
                # $proxy_add_x_forwarded_for`) APPENDS the proxy's own address
                # rather than overwriting the header, so the client's own
                # value survives unchanged at index 0. A client could rotate
                # a fake first entry on every request to get a fresh
                # rate-limit bucket, bypassing both the general per-IP window
                # and the stricter auth:<ip> bucket that throttles
                # password-guessing against /auth/token. This flag is only
                # meant for the single-reverse-proxy topology this repo
                # deploys (one proxy directly in front of one uvicorn
                # worker) -- for that topology the RIGHT-most entry is the
                # one the trusted proxy itself appended, and is the only
                # entry safe to rely on.
                return forwarded.split(",")[-1].strip()
        return request.client.host if request.client else "unknown"

    async def dispatch(self, request: Request, call_next: Callable):
        path = request.url.path
        # NOT _PUBLIC_PATHS: that set exempts the credential endpoints from the
        # API-key gate, which must not also exempt them from throttling.
        if path in _RATE_LIMIT_EXEMPT_PATHS:
            return await call_next(request)
        # Exempt long-lived SSE streams — they hold one connection open for
        # minutes and would instantly exhaust a per-IP sliding window.
        if any(path.startswith(p) for p in self._exempt_prefixes):
            return await call_next(request)

        ip = self._client_ip(request)
        is_auth = path in _AUTH_PATHS
        # Separate key namespace, not just a separate limit: sharing the counter
        # would let ordinary browsing burn the login allowance (locking a user
        # out of their own account) and let an attacker's guesses hide inside
        # normal traffic volume.
        key = f"auth:{ip}" if is_auth else ip
        max_requests = self._auth_max_requests if is_auth else self._max_requests
        window = self._auth_window if is_auth else self._window
        allowed, retry_after = await self._backend.check_and_record(
            key, max_requests, window,
        )

        if not allowed:
            logger.warning(
                "Rate limit exceeded for %s on %s %s",
                ip, request.method, request.url.path,
            )
            return JSONResponse(
                status_code=429,
                content={
                    "error": "RATE_LIMITED",
                    "message": f"Too many requests. Retry after {retry_after}s.",
                },
                headers={"Retry-After": str(retry_after)},
            )

        return await call_next(request)


# ── Exception Handlers ──────────────────────────────────────────────────

# ── Security Headers Middleware ─────────────────────────────────────────

class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Set defensive response headers on every response.

    Sec-4: AURA didn't set X-Content-Type-Options / X-Frame-Options /
    Referrer-Policy / HSTS on responses, leaving the api_gateway public
    surface exposed to MIME-sniffing, clickjacking, and referer-leak
    classes of attacks. HSTS is set only in production to avoid
    breaking the localhost http:// dev flow.

    Headers chosen are the OWASP-recommended minimum set for a JSON
    API. No Content-Security-Policy because the gateway also serves
    no HTML — CSP would have no effect on the API surface and would
    need bespoke per-page values if the frontend were ever co-served.
    """

    def __init__(self, app, *, hsts: bool = False, hsts_max_age: int = 31536000) -> None:
        super().__init__(app)
        self._hsts = hsts
        self._hsts_max_age = hsts_max_age

    def apply_to(self, response) -> None:
        """Set defensive headers on an arbitrary response.

        Sec-4.1: exposed as a public method so global exception handlers
        can call it on their JSONResponse — when ``call_next`` raises,
        the response constructed by an `@app.exception_handler` doesn't
        re-traverse this middleware on its way back to the client, so
        the headers would otherwise be missing on every 4xx/5xx error
        response.
        """
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        if self._hsts:
            response.headers["Strict-Transport-Security"] = (
                f"max-age={self._hsts_max_age}; includeSubDomains"
            )

    async def dispatch(self, request: Request, call_next: Callable):
        response = await call_next(request)
        self.apply_to(response)
        return response


class UploadBodyLimitMiddleware:
    """Refuse an oversized upload from its Content-Length, before the body is read (BUG-179).

    FastAPI parses a multipart body (spooling it to a temp file) *before* the handler
    runs, so the handler's own 413 check only fires after the whole body has been
    received and written to disk. On a single-worker deployment a few concurrent large
    uploads could fill the temp disk first. This rejects on the declared length.

    Limits: only requests that declare Content-Length are caught -- a chunked body has
    no length up front and still falls through to the handler's check. It bounds the
    body, not the file, so ``max_bytes`` should be the file limit plus multipart overhead.
    """

    def __init__(self, app, *, max_bytes: int, upload_path: str = "/api/v1/upload") -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.upload_path = upload_path

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] == "POST" and scope["path"] == self.upload_path:
            for name, value in scope.get("headers", []):
                if name == b"content-length":
                    try:
                        too_big = int(value) > self.max_bytes
                    except ValueError:
                        too_big = False
                    if too_big:
                        response = JSONResponse(
                            {"detail": f"Request body exceeds the {self.max_bytes // (1024 * 1024)}MB upload limit"},
                            status_code=413,
                        )
                        await response(scope, receive, send)
                        return
                    break
        await self.app(scope, receive, send)


class _BodyTooLarge(HTTPException):
    # BUG-455: an HTTPException, because FastAPI turns any other exception raised
    # while it parses a Pydantic body into a 400 "error parsing the body" before
    # this middleware can answer; an HTTPException it re-raises as-is.
    pass


class RequestBodyLimitMiddleware:
    """Bound every request body that is not a file upload (BUG-411).

    FastAPI reads a JSON body whole into memory before validation, and nothing capped
    it: one large POST to a public route such as /auth/token could exhaust the single
    gateway worker's memory. A declared Content-Length over the limit is refused
    before anything is read; a body with no declared length (chunked) is cut off as
    soon as it passes the limit. A POST to ``upload_path`` is left to
    UploadBodyLimitMiddleware, which has its own, larger limit.
    """

    def __init__(self, app, *, max_bytes: int, upload_path: str = "/api/v1/upload") -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.upload_path = upload_path

    def _limit_message(self) -> str:
        return f"Request body exceeds the {self.max_bytes // (1024 * 1024)}MB limit"

    async def _refuse(self, scope, receive, send) -> None:
        response = JSONResponse({"detail": self._limit_message()}, status_code=413)
        await response(scope, receive, send)

    async def __call__(self, scope, receive, send):
        skip = scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS")
        # BUG-539: exempt exactly the one upload route, and only for the method
        # UploadBodyLimitMiddleware covers. A suffix match let any path parameter
        # ending in '/upload' (e.g. PATCH /hooks/upload) skip both limits.
        if skip or (scope["method"] == "POST" and scope["path"] == self.upload_path):
            await self.app(scope, receive, send)
            return
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    if int(value) > self.max_bytes:
                        await self._refuse(scope, receive, send)
                        return
                except ValueError:
                    pass
                break

        received = 0
        started = False

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise _BodyTooLarge(413, self._limit_message())
            return message

        async def tracking_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _BodyTooLarge:
            if not started:
                await self._refuse(scope, receive, send)


def register_exception_handlers(app: FastAPI) -> None:
    """Attach global exception handlers so every error returns structured JSON."""

    def _apply_security_headers(response) -> None:
        # Sec-4.1: walk the app's user_middleware to find the
        # SecurityHeadersMiddleware instance and apply its headers
        # to error responses. The middleware's dispatch path doesn't
        # run for exception-handler-produced responses because
        # `await call_next(request)` raised before the dispatch
        # reached the post-call_next header block. Look up by class
        # name so this stays decoupled from import order (the
        # service_factory registers the middleware AFTER calling
        # register_exception_handlers in some flows).
        for mw in app.user_middleware:
            cls = getattr(mw, "cls", None)
            if cls is not None and cls.__name__ == "SecurityHeadersMiddleware":
                kwargs = getattr(mw, "kwargs", None) or {}
                hsts = bool(kwargs.get("hsts", False))
                response.headers["X-Content-Type-Options"] = "nosniff"
                response.headers["X-Frame-Options"] = "DENY"
                response.headers["Referrer-Policy"] = "no-referrer"
                if hsts:
                    response.headers["Strict-Transport-Security"] = (
                        "max-age=31536000; includeSubDomains"
                    )
                return

    def _apply_cors_and_request_id(request: Request, response) -> None:
        # BUG-541: Starlette runs the Exception handler in ServerErrorMiddleware,
        # outside every user middleware, so an unhandled 500 skips CORSMiddleware
        # and RequestIDMiddleware. Without Access-Control-Allow-Origin a cross-origin
        # browser sees only 'Failed to fetch' and can never read the request_id.
        request_id = getattr(request.state, "request_id", None)
        if request_id:
            response.headers["X-Request-ID"] = request_id
        origin = request.headers.get("origin")
        if not origin:
            return
        for mw in app.user_middleware:
            if getattr(mw, "cls", None) is CORSMiddleware:
                cors = CORSMiddleware(app=None, **(getattr(mw, "kwargs", None) or {}))
                response.headers.update(cors.simple_headers)
                if (cors.allow_all_origins and "cookie" in request.headers) or (
                    not cors.allow_all_origins and cors.is_allowed_origin(origin)
                ):
                    cors.allow_explicit_origin(response.headers, origin)
                return

    @app.exception_handler(AuraError)
    async def _handle_aura_error(request: Request, exc: AuraError):
        request_id = getattr(request.state, "request_id", None)
        payload = exc.to_dict()
        if request_id:
            payload["request_id"] = request_id
        logger.warning(
            "AuraError %s on %s %s: %s",
            exc.error_code,
            request.method,
            request.url.path,
            exc.message,
        )
        resp = JSONResponse(status_code=exc.status_code, content=payload)
        _apply_security_headers(resp)
        return resp

    @app.exception_handler(RequestValidationError)
    async def _handle_invalid_request(request: Request, exc: RequestValidationError):
        """FastAPI's answer repeats what it refuses. NaN and half of an emoji cannot be written in one, and the
        refusal became a 500 (BUG-731): then the answer says what was wrong and where."""
        try:
            return await request_validation_exception_handler(request, exc)
        except ValueError:
            errors = [{part: error[part] for part in ("type", "loc", "msg")} for error in exc.errors()]
            return Response(json.dumps({"detail": errors}), status_code=422, media_type="application/json")

    @app.exception_handler(Exception)
    async def _handle_unhandled(request: Request, exc: Exception):
        request_id = getattr(request.state, "request_id", None)
        logger.exception("Unhandled exception on %s %s", request.method, request.url.path)
        payload = {
            "error": "INTERNAL_ERROR",
            "message": "An unexpected error occurred",
        }
        if request_id:
            payload["request_id"] = request_id
        resp = JSONResponse(status_code=500, content=payload)
        _apply_security_headers(resp)
        _apply_cors_and_request_id(request, resp)
        return resp
