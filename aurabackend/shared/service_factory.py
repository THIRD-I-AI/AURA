"""
AURA Service Factory
=====================
One function to rule them all.  Every microservice calls ``create_service()``
instead of raw ``FastAPI()`` and gets CORS, logging, error handling, request-ID
tracking, and a standard ``/health`` endpoint — for free.

Usage:
    from shared.service_factory import create_service

    app = create_service(
        name="Code Generation",
        service_tag="code_generation",
    )

    @app.post("/generate_code")
    async def generate_code(...):
        ...
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from typing import Any, AsyncGenerator, Awaitable, Callable, Mapping, Optional

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from shared.config import settings
from shared.logging_config import get_logger, setup_logging
from shared.middleware import (
    APIKeyMiddleware,
    AuditLogMiddleware,
    JWTAuthMiddleware,
    RateLimitMiddleware,
    RequestBodyLimitMiddleware,
    RequestIDMiddleware,
    RequestLoggingMiddleware,
    SecurityHeadersMiddleware,
    UploadBodyLimitMiddleware,
    register_exception_handlers,
)
from shared.observability import init_metrics, init_sentry

logger = get_logger("aura.factory")


HealthCheck = Callable[[], Awaitable[Optional[str]]]
"""A health probe — returns ``None`` when healthy, or a short error string."""

OpsCheck = Callable[[], Awaitable[str]]
"""An operational probe — its one-word answer is reported under ``ops``, beside
``checks``, and never changes ``status`` or the HTTP code."""

# The limit counts per address, and the gateway's one address stands for every user and every pipeline (BUG-704).
_INTERNAL_RATE_LIMIT = 6000


def create_service(
    *,
    name: str,
    service_tag: str,
    version: str = "2.0.0",
    description: str | None = None,
    lifespan: Optional[Callable[..., Any]] = None,
    health_checks: Optional[Mapping[str, HealthCheck]] = None,
    ops_checks: Optional[Mapping[str, OpsCheck]] = None,
    health_check_timeout: float = 2.0,
    public: bool = False,
) -> FastAPI:
    """
    Build a fully-configured FastAPI application.

    Parameters
    ----------
    name : str
        Human-readable service name, e.g. ``"Code Generation"``.
    service_tag : str
        Machine identifier, e.g. ``"code_generation"``.  Used in health
        responses and log prefixes.
    version : str
        SemVer string shown in OpenAPI docs.
    description : str | None
        Optional long description for the API docs.
    lifespan : callable | None
        Optional async context-manager for startup/shutdown logic.
        Signature must match ``async def lifespan(app: FastAPI)``.
    public : bool
        Browsers reach the service directly, so one address is one visitor and
        ``AURA_RATE_LIMIT_REQUESTS`` applies as it is. Only the gateway is.

    Returns
    -------
    FastAPI
        Ready-to-serve application with:
        • CORS middleware  (reads ``settings.cors_origins``)
        • Request-ID middleware  (``X-Request-ID``)
        • Request-logging middleware
        • Structured exception handlers for ``AuraError`` tree
        • ``GET /health`` endpoint
    """

    # ── Ensure logging is configured ────────────────────────────────────
    setup_logging(
        level=settings.log_level,
        fmt=settings.log_format,
        log_file=settings.log_file,
    )

    # Init Sentry before app creation so errors during startup are captured.
    # No-op when AURA_SENTRY_DSN is unset.
    init_sentry(service_tag=service_tag)

    # ── Wrap user-supplied lifespan if needed ────────────────────────────
    @asynccontextmanager
    async def _default_lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        logger.info("Starting AURA %s service (env=%s)", name, settings.environment)
        yield
        logger.info("Shutting down AURA %s service", name)

    effective_lifespan = lifespan or _default_lifespan

    # ── Create the app ──────────────────────────────────────────────────
    app = FastAPI(
        title=f"AURA {name} Service",
        description=description or f"AURA {name} — part of the AURA analytics platform",
        version=version,
        lifespan=effective_lifespan,
    )

    # ── Middleware (order matters: the LAST add_middleware call is the OUTERMOST layer) ──
    #  0. Upload body limit -- added before CORS so its 413 still carries CORS headers (BUG-179).
    #     25MB file limit (shared/file_service.py) + 1MB multipart overhead; AURA_MAX_UPLOAD_BODY_BYTES overrides.
    app.add_middleware(
        UploadBodyLimitMiddleware,
        max_bytes=int(os.getenv("AURA_MAX_UPLOAD_BODY_BYTES", str(26 * 1024 * 1024))),
    )
    #  1. Every other request body (BUG-411); AURA_MAX_REQUEST_BODY_BYTES overrides 16MB.
    app.add_middleware(
        RequestBodyLimitMiddleware,
        max_bytes=int(os.getenv("AURA_MAX_REQUEST_BODY_BYTES", str(16 * 1024 * 1024))),
    )
    #  3. JWT auth  (opt-in — AURA_JWT_ENABLED=true)
    if settings.jwt_enabled:
        app.add_middleware(JWTAuthMiddleware)
        logger.info("JWT authentication ENABLED for %s", name)
    #  4. API Key auth  (opt-in — only when AURA_API_KEY is set)
    if settings.api_key:
        app.add_middleware(APIKeyMiddleware, api_key=settings.api_key)
        logger.info("API key authentication ENABLED for %s", name)
    #  BUG-413: rate limiting is added AFTER the auth middlewares, so it wraps them.
    #  It used to sit inside JWT, whose 401 returned before the limiter ever counted the
    #  request -- token-less traffic to protected routes was never throttled.
    #  2. Rate limiting  (env-driven; can be disabled via AURA_RATE_LIMIT_ENABLED=0)
    if settings.rate_limit_enabled:
        from shared.rate_limit import get_rate_limit_backend
        rl_backend = get_rate_limit_backend()
        rate_limit = settings.rate_limit_requests if public else max(settings.rate_limit_requests, _INTERNAL_RATE_LIMIT)
        app.add_middleware(
            RateLimitMiddleware,
            requests_per_window=rate_limit,
            window_seconds=settings.rate_limit_window_seconds,
            backend=rl_backend,
        )
        logger.info(
            "Rate limiting ENABLED for %s (%d req / %ds per IP)",
            name, rate_limit, settings.rate_limit_window_seconds,
        )
    else:
        logger.warning("Rate limiting DISABLED for %s (AURA_RATE_LIMIT_ENABLED=false)", name)
    #  5. Request-ID  (sets request.state.request_id)
    app.add_middleware(RequestIDMiddleware)
    #  6. Request logging  (uses request_id set above)
    app.add_middleware(RequestLoggingMiddleware)
    #  7. TRAIGA audit log  (no-op unless AURA_AUDIT_ENABLED=true)
    #     Records every non-health request to the immutable hash-chained
    #     JSONL on the audit PVC mounted by the Helm chart.
    app.add_middleware(AuditLogMiddleware)
    #  CORS -- added near-LAST on purpose (BUG-223). Starlette makes the last-added
    #  middleware the OUTERMOST, so CORS must be added after rate-limit / JWT / API-key
    #  for their 401/429 responses to carry Access-Control-Allow-Origin; otherwise the
    #  browser hides the real status behind an opaque CORS failure. Only the security
    #  headers (and metrics) are added after it, so they still wrap every response.
    # Explicit methods/headers when allow_credentials=True; wildcard + credentials
    # is spec-violating and browsers silently drop such responses. Expose the
    # request-id header so the frontend can surface it in error reports.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS", "HEAD"],
        allow_headers=[
            "Authorization", "Content-Type", "X-API-Key", "X-Request-ID",
            "X-AURA-Signature", "X-AURA-Event", "X-AURA-Delivery",
            "X-Upload-Id", "X-Workspace-Id",
            "Last-Event-ID", "Accept", "Origin",
        ],
        expose_headers=["X-Request-ID"],
    )
    #  8. Security headers  (Sec-4 — sets X-Content-Type-Options /
    #     X-Frame-Options / Referrer-Policy on every response. HSTS only
    #     in production so the http:// localhost dev flow stays working.)
    app.add_middleware(
        SecurityHeadersMiddleware,
        hsts=settings.is_production,
    )

    # ── Exception handlers ──────────────────────────────────────────────
    register_exception_handlers(app)

    # ── Prometheus /metrics  (no-op when dep missing or disabled) ───────
    init_metrics(app, service_tag=service_tag)

    # ── OpenTelemetry Tracing ───────────────────────────────────────────
    try:

        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        # Only init provider if not already initialized
        if not isinstance(trace.get_tracer_provider(), TracerProvider):
            resource = Resource.create({"service.name": service_tag, "service.version": version})
            provider = TracerProvider(resource=resource)
            # Default to jaeger if env var is set
            otlp_endpoint = os.environ.get("AURA_OTLP_ENDPOINT")
            if otlp_endpoint:
                processor = BatchSpanProcessor(OTLPSpanExporter(endpoint=otlp_endpoint))
                provider.add_span_processor(processor)
            trace.set_tracer_provider(provider)

        FastAPIInstrumentor.instrument_app(app, excluded_urls="health,healthz,ready,metrics")
        logger.info("OpenTelemetry instrumentation ENABLED for %s", name)
    except ImportError:
        logger.warning("OpenTelemetry SDK not installed; tracing disabled for %s", name)

    # ── Standard health endpoint ────────────────────────────────────────
    # When `health_checks` is provided, each probe runs in parallel with a
    # bounded timeout. The endpoint returns 503 if any probe fails or times out.
    # `ops_checks` (BUG-581) report one word each under `ops`, beside `checks`.
    # They never change `status` or the HTTP code the compose healthcheck reads
    # (a stale backup must not get the gateway restarted), and the UIs that draw
    # every `checks` entry as a service node never see them.
    checks = dict(health_checks or {})
    ops = dict(ops_checks or {})

    async def _run_probe(probe: HealthCheck) -> Optional[str]:
        try:
            return await asyncio.wait_for(probe(), timeout=health_check_timeout)
        except asyncio.TimeoutError:
            return f"timeout after {health_check_timeout}s"
        except Exception as exc:  # noqa: BLE001 — surface message, never crash /health
            return f"{type(exc).__name__}: {exc}"

    async def _run_ops(probe: OpsCheck) -> str:
        try:
            return await asyncio.wait_for(probe(), timeout=health_check_timeout)
        except Exception as exc:  # noqa: BLE001 — an ops probe must never crash or gate /health
            logger.warning("%s /health ops probe failed: %s: %s", service_tag, type(exc).__name__, exc)
            return "unknown"

    @app.get("/health")
    async def health():
        base = {
            "status": "healthy",
            "service": service_tag,
            "version": version,
            # BUG-204: which commit is actually running (set at image build); 'unknown' outside CD builds.
            "build": os.getenv("AURA_GIT_SHA", "unknown"),
            "environment": settings.environment,
        }
        if ops:
            base["ops"] = dict(zip(ops.keys(), await asyncio.gather(*(_run_ops(p) for p in ops.values()))))
        if not checks:
            return base
        results = await asyncio.gather(*(_run_probe(p) for p in checks.values()))
        details = dict(zip(checks.keys(), results))
        unhealthy = {k: v for k, v in details.items() if v is not None}
        if unhealthy:
            # BUG-540: /health is public and unthrottled; probe messages carry raw
            # driver/filesystem text (DB user, host:port, mount paths). Keep that
            # detail in the operator log and give callers only pass/fail per check.
            logger.warning("%s /health degraded: %s", service_tag, unhealthy)
            return JSONResponse(
                status_code=503,
                content={
                    **base,
                    "status": "degraded",
                    "checks": {k: "failing" if k in unhealthy else "ok" for k in checks},
                },
            )
        return {**base, "checks": {k: "ok" for k in checks}}

    logger.info(
        "AURA %s service created (CORS origins=%s)", name, settings.cors_origins,
    )
    return app
