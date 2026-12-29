"""
AURA API Gateway — Enterprise Orchestrator
============================================
Mounts all domain routers, starts background services (evolution engine,
pipeline monitor), and exposes a unified system health endpoint.
"""
from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import AsyncGenerator, Optional

import httpx

from shared.logging_config import get_logger
from shared.service_factory import create_service

logger = get_logger("aura.api_gateway")


# ── Lifespan: start/stop background services ──────────────────────

_UASR_URL = os.getenv("AURA_UASR_URL", "http://localhost:8009")
_UASR_POLL_INTERVAL = float(os.getenv("AURA_UASR_POLL_SECONDS", "5"))
_FILE_METADATA_REFRESH_INTERVAL = float(
    os.getenv("AURA_FILE_METADATA_REFRESH_SECONDS", "60"),
)


async def _file_metadata_refresh_loop(stop_event: asyncio.Event) -> None:
    """Sprint P-2a — defensive 60s refresh of gateway_file_metadata.

    The upload endpoint already pushes a populate task on every new
    file, so this loop is a safety net for: (a) files placed in the
    upload dir out-of-band (e.g. scp'd by an operator), (b) files
    whose mtime changes after upload (a manual edit), (c) dropped
    background tasks. Each tick walks the upload dir, re-indexes
    anything stale, and prunes rows for missing files.

    Never raises — exceptions are logged at debug so a momentary DB
    blip doesn't spam the warning channel."""
    from api_gateway import persistence
    from api_gateway.routers.workspaces import _UPLOADS_ROOT
    from shared.upload_migration import migrate_flat_uploads_to_default

    # BUG-382: this was hard-coded to <app>/data/uploads -- empty in the container,
    # where uploads live under AURA_UPLOADS_ROOT (/data/uploads) -- so every tick
    # pruned every tenant's cached file metadata. Use the root the uploads use.
    upload_dir = _UPLOADS_ROOT
    try:
        migrate_flat_uploads_to_default(str(upload_dir))
    except Exception as exc:
        logger.warning("upload migration skipped (non-fatal): %s", exc)
    from shared.upload_retention import expire_verify_uploads

    while not stop_event.is_set():
        try:
            removed: list = []
            expired = await asyncio.to_thread(expire_verify_uploads, str(upload_dir), None, removed)
            if expired:
                logger.info("expired %d verification upload(s)", expired)
            from shared.file_service import purge_upload_metadata

            for tenant_dir, name in removed:
                # BUG-461: the directory is the tenant's slug, which is the tenant
                # id itself for the UUID org ids and "default" that own these.
                # Each purge stands alone: the file is already gone from disk, so
                # no later pass would retry the rows a failed purge left behind.
                try:
                    await purge_upload_metadata(tenant_dir, name)
                except Exception as exc:
                    logger.warning("metadata purge for expired upload %s failed: %s", name, exc)
        except Exception as exc:
            logger.debug("verification upload expiry failed: %s", exc)
        try:
            stats = await persistence.refresh_stale_file_metadata(str(upload_dir))
            if stats["indexed"] or stats["pruned"]:
                logger.debug("file_metadata refresh: %s", stats)
        except Exception as exc:
            logger.debug("file_metadata refresh tick failed: %s", exc)
        try:
            await asyncio.wait_for(
                stop_event.wait(),
                timeout=_FILE_METADATA_REFRESH_INTERVAL,
            )
        except asyncio.TimeoutError:
            pass


# BUG-465: the uasr:metrics event is untenanted, so every subscriber sees it. Only
# deployment-wide aggregates go out; per_source names every tenant's sources and
# their drift statistics.
_UASR_PUBLIC_METRIC_KEYS = (
    "hu_score", "total_sources", "total_events", "resolved_events",
    "global_resolution_rate", "global_avg_latency", "computed_at", "trend",
)


def _uasr_service_headers() -> dict:
    """A short-lived bearer token for the gateway's own calls to UASR.

    BUG-465: the metrics poller and the /system/health probe sent no credentials, so
    with AURA_JWT_ENABLED (prod) UASR answered 401 and Hu was never published. The
    gateway and UASR share the signing secret; the token names the gateway, no user.
    """
    from datetime import timedelta

    from shared.auth import create_access_token

    token = create_access_token({"sub": "service:api_gateway"}, expires_delta=timedelta(minutes=5))
    return {"Authorization": f"Bearer {token}"}


async def _uasr_metrics_poller(stop_event: asyncio.Event) -> None:
    """Poll UASR metrics every few seconds and publish to ``uasr:metrics``."""
    from shared.streaming_manager import StreamEvent, streaming_manager

    topic = "uasr:metrics"
    async with httpx.AsyncClient(timeout=5) as client:
        while not stop_event.is_set():
            try:
                r = await client.get(f"{_UASR_URL}/uasr/metrics", headers=_uasr_service_headers())
                if r.status_code == 200:
                    report = r.json()
                    await streaming_manager.publish(StreamEvent(
                        topic=topic, event_type="data",
                        payload={k: report.get(k) for k in _UASR_PUBLIC_METRIC_KEYS},
                    ))
                else:
                    logger.debug("UASR metrics poll returned HTTP %s", r.status_code)
            except Exception as exc:
                logger.debug("UASR metrics poll failed: %s", exc)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=_UASR_POLL_INTERVAL)
            except asyncio.TimeoutError:
                pass


def _start_evolution_engine() -> None:
    """The engine's hourly loop. A deployment that switches the evolution family off does without it, too (BUG-738)."""
    if "evolution" in _DISABLED_ROUTERS:
        return
    try:
        from evolution.engine import get_evolution_engine
        get_evolution_engine().start()
        logger.info("Evolution engine started")
    except Exception as exc:
        logger.warning("Could not start evolution engine: %s", exc)


async def _choose_ai_provider() -> None:
    """The first choice loads the providers' libraries and asks for a local Ollama. BUG-739: it was left to the first
    question after a start, which stopped every other request for as long as it took."""
    from shared.llm_provider import get_llm
    try:
        await asyncio.to_thread(get_llm)
    except ValueError as exc:  # AURA_LLM_PROVIDER names one that does not exist; each question will say so, too
        logger.error("No AI provider: %s", exc)


@asynccontextmanager
async def _lifespan(app) -> AsyncGenerator[None, None]:
    # Run Alembic migrations to head — single source of truth for schema.
    # Falls back to create_all() if Alembic fails (e.g. dev environments
    # without the migration tree installed).
    try:
        from shared.db_migrations import run_migrations_to_head
        await run_migrations_to_head()
        logger.info("Alembic migrations applied (head)")
    except Exception as exc:
        logger.warning("Alembic migrations failed, falling back to create_all: %s", exc)
        try:
            from evolution.db import init_evolution_db
            from metadata_store.db import init_db
            await init_db()
            await init_evolution_db()
            logger.info("DB tables initialised via create_all (fallback)")
        except Exception as exc2:
            logger.warning("DB init failed (non-fatal): %s", exc2)

    # Sprint P-1: initialise the gateway's own persistence (query
    # history + saved queries + share tokens). Tables auto-create on
    # first run; safe to re-invoke. Without this, the routes that
    # read/write the SQL-backed stores would fail on cold start.
    try:
        from api_gateway.persistence import init_database as init_gateway_persistence
        await init_gateway_persistence()
        logger.info("Gateway persistence ready")
    except Exception as exc:
        logger.warning("Gateway persistence init failed (non-fatal): %s", exc)

    _start_evolution_engine()
    ai_provider_task = asyncio.create_task(_choose_ai_provider())

    # Start UASR metrics poller
    uasr_stop = asyncio.Event()
    uasr_task = asyncio.create_task(_uasr_metrics_poller(uasr_stop))
    logger.info("UASR metrics poller started (interval=%ss)", _UASR_POLL_INTERVAL)

    # Start outbound webhook dispatcher
    try:
        from shared.webhook_dispatcher import webhook_dispatcher
        await webhook_dispatcher.start()
        logger.info("Webhook dispatcher started")
    except Exception as exc:
        logger.warning("Could not start webhook dispatcher: %s", exc)

    # Start saved-query in-process scheduler
    try:
        from api_gateway.routers.queries import start_saved_query_scheduler
        await start_saved_query_scheduler()
        logger.info("Saved-query scheduler started")
    except Exception as exc:
        logger.warning("Could not start saved-query scheduler: %s", exc)

    # Sprint P-2a: file metadata cache refresh tick. Walks the upload
    # dir every 60s; re-indexes anything whose mtime changed and
    # prunes rows for deleted files. Defensive fallback to the
    # upload-time hook in files.py.
    file_meta_stop = asyncio.Event()
    file_meta_task = asyncio.create_task(_file_metadata_refresh_loop(file_meta_stop))
    logger.info("File metadata refresh loop started (interval=60s)")

    # counterfactual_service/main.py has an @app.on_event("startup") hook that
    # calls signing.validate_signing_config() to fail loudly on a broken
    # PRODUCTION signing key (rather than degrading silently to unsigned
    # artifacts the first time sign_bytes/verify_bytes is lazily called). That
    # hook never fires here: the gateway mounts the counterfactual service
    # in-process and calls its handlers directly, it never runs that app's own
    # ASGI lifespan. Deliberately NOT wrapped in try/except like its neighbors
    # below — validate_signing_config() only raises when settings.is_production
    # is true AND every key source failed, and letting that RuntimeError
    # propagate is the entire point (crash the deploy instead of shipping
    # unsigned "verified" certificates). In dev/CI (is_production False by
    # default) it falls through to a persisted/ephemeral key and returns
    # normally, so this can't break local startup or the test suite.
    from counterfactual_service import signing
    signing.validate_signing_config()

    # S31b: LOAD pre-computed demo artifacts (instant, CPU-free), if this deployment
    # ran `python -m counterfactual_service.warm_demos`. We deliberately do NOT
    # compute audits here: five of them would slow every start. A scenario without
    # one is computed when it is first asked for (BUG-645).
    try:
        from counterfactual_service.main import load_persisted_demo_artifacts
        loaded = load_persisted_demo_artifacts()
        if loaded:
            logger.info("Loaded %d pre-computed demo artifact(s)", loaded)
        else:
            logger.info("No pre-computed demo artifacts; each demo is computed when first asked for")
    except Exception as exc:
        logger.warning("Could not load demo artifacts (non-fatal): %s", exc)

    yield  # ── application runs ──

    ai_provider_task.cancel()

    # Stop file-metadata refresh
    file_meta_stop.set()
    try:
        await asyncio.wait_for(file_meta_task, timeout=2)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        file_meta_task.cancel()

    # Stop UASR poller
    uasr_stop.set()
    try:
        await asyncio.wait_for(uasr_task, timeout=2)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        uasr_task.cancel()

    # Stop webhook dispatcher
    # Bounded like the two stops above. An unbounded await here hung the
    # ASGI shutdown for 20+ minutes on CI (faulthandler caught it in
    # tests/test_synthetic_api.py teardown, exiting `with TestClient(app)`),
    # which is what took Backend Tests to its job timeout.
    try:
        from shared.webhook_dispatcher import webhook_dispatcher
        await asyncio.wait_for(webhook_dispatcher.stop(), timeout=5)
    except Exception:
        pass

    # Stop saved-query scheduler
    try:
        from api_gateway.routers.queries import stop_saved_query_scheduler
        await asyncio.wait_for(stop_saved_query_scheduler(), timeout=5)
    except Exception:
        pass

    # Sprint P-3 finding #6: drain the PostgreSQL connection pool registry
    try:
        from api_gateway.routers.queries import close_all_pg_pools
        await asyncio.wait_for(close_all_pg_pools(), timeout=5)
    except Exception:
        pass

    # Stop evolution engine gracefully
    try:
        from evolution.engine import get_evolution_engine
        get_evolution_engine().stop()
    except Exception:
        pass


# ── Create the app ─────────────────────────────────────────────────

async def _check_db() -> str | None:
    """SELECT 1 against the gateway DB. Returns None on success.

    Without this the gateway's /health could not fail: create_service returns a
    bare {"status": "healthy"} whenever no probes are supplied, so an unreachable
    or unwritable database still answered 200 and every orchestrator, uptime
    check and load balancer read the service as fine. metadata_store has had the
    correct pattern all along; it was simply never applied to the two services
    this deployment actually runs.
    """
    try:
        from sqlalchemy import text

        from api_gateway.persistence import get_engine

        async with get_engine().connect() as conn:
            await conn.execute(text("SELECT 1"))
        return None
    except Exception as exc:  # noqa: BLE001 — surface the message to the caller
        return f"db unreachable: {type(exc).__name__}: {exc}"


async def _check_data_dir() -> str | None:
    """Confirm the state directory is present and writable.

    A full or read-only volume is the failure this box is most likely to hit:
    SQLite, the signing keys and every upload live on one mount, and a read-only
    remount leaves the process running and answering while silently unable to
    persist anything.
    """
    import tempfile

    from api_gateway.persistence import database_url

    url = database_url()
    if not url.startswith("sqlite"):
        return None  # server-backed DB: _check_db already covers reachability
    target = os.path.dirname(url.split("///")[-1]) or "."
    try:
        if not os.path.isdir(target):
            return f"state dir missing: {target}"
        with tempfile.TemporaryFile(dir=target):
            pass
        return None
    except OSError as exc:
        return f"state dir not writable: {type(exc).__name__}: {exc}"


# BUG-581: the nightly backup failed for 58 days and only backup.log knew.
# deploy/aws-free-tier/backup.sh records every run here, on the data volume.
BACKUP_STATUS_FILE = "/data/state/backup_status.json"
# The cron runs daily; 2h of slack covers a slow run without hiding a missed night.
BACKUP_MAX_AGE = timedelta(hours=26)


def backup_state(status_file: str) -> str:
    """The last backup run as one word: ok (succeeded within BACKUP_MAX_AGE), stale,
    failed (or its record is unreadable) or missing.

    /health is public (BUG-540): callers get the word, never the record's times,
    paths or error text.
    """
    try:
        with open(status_file, encoding="utf-8") as fh:
            record = json.load(fh)
    except FileNotFoundError:
        return "missing"
    except (OSError, ValueError) as exc:
        logger.warning("backup status %s unreadable: %s", status_file, exc)
        return "failed"
    if not isinstance(record, dict) or record.get("status") != "ok":
        return "failed"
    try:
        finished = datetime.fromisoformat(str(record.get("finished_at")))
    except ValueError:
        return "stale"  # an ok record with no readable time proves nothing about freshness
    if finished.tzinfo is None:
        finished = finished.replace(tzinfo=timezone.utc)
    return "ok" if datetime.now(timezone.utc) - finished <= BACKUP_MAX_AGE else "stale"


async def _check_backup() -> str:
    return backup_state(BACKUP_STATUS_FILE)


app = create_service(
    name="API Gateway",
    service_tag="api_gateway",
    description="Enterprise self-healing data analytics platform gateway",
    lifespan=_lifespan,
    health_checks={"db": _check_db, "data_dir": _check_data_dir},
    ops_checks={"backup": _check_backup},
    public=True,
)


# ── Mount routers under /api/v1 ────────────────────────────────────
# All domain routers are versioned. Infrastructure endpoints (/health,
# /system/*, /) stay at root so load balancers and probes don't break.

_API_V1 = "/api/v1"

from api_gateway.routers.approvals import router as approvals_router
from api_gateway.routers.auth import router as auth_router
from api_gateway.routers.chat import router as chat_router
from api_gateway.routers.collab import router as collab_router
from api_gateway.routers.connections import router as connections_router
from api_gateway.routers.counterfactual import router as counterfactual_router
from api_gateway.routers.dashboards import router as dashboards_router
from api_gateway.routers.etl import router as etl_router
from api_gateway.routers.files import router as files_router
from api_gateway.routers.inbound_hooks import router as inbound_hooks_router
from api_gateway.routers.lineage import router as lineage_router
from api_gateway.routers.pipelines import router as pipelines_router
from api_gateway.routers.queries import router as queries_router
from api_gateway.routers.stream import router as stream_router
from api_gateway.routers.synthetic import router as synthetic_router
from api_gateway.routers.webhooks import router as webhooks_router
from api_gateway.routers.workspaces import router as workspaces_router

# Route families a deployment can switch off. Each is a surface with no screen in
# the frontend; a deployment that does not use one should not carry it -- every
# mounted route is something to authenticate, rate-limit and keep correct.
# AURA_DISABLED_ROUTERS is a comma-separated list of these names.
OPTIONAL_ROUTERS = frozenset({"agent", "approvals", "evolution", "synthetic"})


def disabled_routers(raw: Optional[str] = None) -> frozenset:
    """Parse AURA_DISABLED_ROUTERS. An unknown name is an error, not a no-op: a typo
    would otherwise leave switched on the very surface the operator meant to remove."""
    value = os.getenv("AURA_DISABLED_ROUTERS", "") if raw is None else raw
    names = frozenset(n.strip().lower() for n in value.split(",") if n.strip())
    unknown = names - OPTIONAL_ROUTERS
    if unknown:
        raise ValueError(
            f"AURA_DISABLED_ROUTERS names unknown router(s) {sorted(unknown)}; "
            f"it accepts: {sorted(OPTIONAL_ROUTERS)}"
        )
    return names


_DISABLED_ROUTERS = disabled_routers()
if _DISABLED_ROUTERS:
    logger.info("Routers switched off by AURA_DISABLED_ROUTERS: %s", sorted(_DISABLED_ROUTERS))

app.include_router(auth_router, prefix=_API_V1)
if "approvals" not in _DISABLED_ROUTERS:
    app.include_router(approvals_router, prefix=_API_V1)
app.include_router(workspaces_router, prefix=_API_V1)
app.include_router(chat_router, prefix=_API_V1)
app.include_router(files_router, prefix=_API_V1)
app.include_router(connections_router, prefix=_API_V1)
app.include_router(queries_router, prefix=_API_V1)
app.include_router(dashboards_router, prefix=_API_V1)
app.include_router(lineage_router, prefix=_API_V1)
app.include_router(etl_router, prefix=_API_V1)
app.include_router(pipelines_router, prefix=_API_V1)
if "synthetic" not in _DISABLED_ROUTERS:
    app.include_router(synthetic_router, prefix=_API_V1)
app.include_router(stream_router, prefix=_API_V1)
app.include_router(webhooks_router, prefix=_API_V1)
app.include_router(inbound_hooks_router, prefix=_API_V1)
app.include_router(counterfactual_router, prefix=_API_V1)
# Collab WS sits at the root, not /api/v1/, because browsers cannot send
# auth headers on WebSocket handshakes — keeping it off the JWT-guarded
# prefix avoids the accidental block that the auth middleware would do.
app.include_router(collab_router)

# Agentic DE framework
if "agent" not in _DISABLED_ROUTERS:
    try:
        from agents.api import router as agent_router
        app.include_router(agent_router, prefix=_API_V1)
    except ImportError:
        logger.info("Agent framework not available — skipping")

# Streaming pipeline engine
try:
    from pipeline.streaming.streaming_api import router as streaming_router
    app.include_router(streaming_router, prefix=_API_V1)
except ImportError:
    logger.info("Streaming engine not available — skipping")

# Evolution engine API
if "evolution" not in _DISABLED_ROUTERS:
    try:
        from evolution.api import router as evolution_router
        app.include_router(evolution_router, prefix=_API_V1)
        logger.info("Evolution engine API mounted at %s/evolution", _API_V1)
    except ImportError as exc:
        logger.warning("Evolution API not available: %s", exc)


# ── Unified system health endpoint ─────────────────────────────────

# BUG-429: these were hard-coded to localhost, which inside the gateway container is
# the gateway itself, so every containerized deployment reported them down and the
# whole system "critical". Each is probed at the address the gateway is configured
# with, and a service this deployment does not configure is left out of the report
# rather than counted as down.
_SERVICE_URL_ENV = {
    "code_generation":   "AURA_CODEGEN_URL",
    "database_service":  "AURA_CONNECTORS_URL",
    "execution_sandbox": "AURA_SANDBOX_URL",
    "scheduler":         "AURA_SCHEDULER_URL",
    "insights":          "AURA_INSIGHTS_URL",
    "metadata_store":    "AURA_METADATA_URL",
}


def _configured_services() -> dict:
    services = {
        name: f"{os.environ[env].rstrip('/')}/health"
        for name, env in _SERVICE_URL_ENV.items() if os.environ.get(env)
    }
    # UASR is its own container; the module resolves its address into _UASR_URL above.
    services["uasr"] = f"{_UASR_URL}/health"
    return services


# BUG-423: also served under /api/v1. The root path is what the frontend used to
# call, but the deployed proxy forwards only /api/* and /health to the gateway, so
# the browser got the SPA's index.html back and the cockpit never loaded health.
@app.get(f"{_API_V1}/system/health")
@app.get("/system/health")
async def system_health():
    """
    Poll every microservice and return a unified health report.
    Also fetches the latest Hᵤ healing score from UASR.

    The API gateway itself always counts as healthy (it's serving this
    request). If no optional services respond, the endpoint still
    returns a useful result for the dashboard.
    """
    results: dict = {"api_gateway": {"status": "healthy"}}
    services = _configured_services()

    async def healing_score(client: httpx.AsyncClient):
        try:
            r = await client.get(f"{_UASR_URL}/uasr/metrics", headers=_uasr_service_headers())
            return r.json().get("hu_score") if r.status_code == 200 else None
        except Exception:
            return None

    # All at once: a stopped UASR answers neither question, and asking them in turn took
    # 4.7 s, close to the browser's 5 s limit (BUG-642).
    async with httpx.AsyncClient(timeout=2.0) as client:
        hu_score, *responses = await asyncio.gather(
            healing_score(client),
            *[client.get(url) for url in services.values()],
            return_exceptions=True,
        )

    for name, resp in zip(services.keys(), responses):
        if isinstance(resp, Exception):
            results[name] = {"status": "down", "error": str(resp)}
        elif resp.status_code == 200:
            results[name] = {"status": "healthy"}
        else:
            results[name] = {"status": "degraded", "http_status": resp.status_code}

    healthy = sum(1 for v in results.values() if v["status"] == "healthy")
    total = len(results)
    overall = (
        "healthy" if healthy == total
        else "degraded" if healthy >= total // 2
        else "critical"
    )

    # Circuit breaker states
    try:
        from shared.circuit_breaker import all_breaker_states
        circuit_breakers = all_breaker_states()
    except Exception:
        circuit_breakers = {}

    # Publish snapshot to the streaming manager so the LiveDashboard gets it
    try:
        from shared.streaming_manager import TOPIC_SYSTEM, streaming_manager
        from shared.tasks import fire_and_forget
        fire_and_forget(streaming_manager.publish(
            __import__("shared.streaming_manager", fromlist=["StreamEvent"]).StreamEvent(
                topic=f"{TOPIC_SYSTEM}:health",
                event_type="data",
                payload={
                    "overall": overall,
                    "healthy_services": healthy,
                    "total_services": total,
                    "hu_score": hu_score,
                },
            )
        ), name="health-broadcast")
    except Exception as exc:
        logger.debug("health snapshot broadcast scheduling failed: %s", exc)

    return {
        "overall": overall,
        "healthy_services": healthy,
        "total_services": total,
        "services": results,
        "hu_score": hu_score,
        "circuit_breakers": circuit_breakers,
    }


@app.get("/system/evolution")
async def evolution_summary():
    """Quick summary of the self-evolution engine state."""
    try:
        from evolution.engine import get_evolution_engine
        engine = get_evolution_engine()
        return {
            "running": engine._running,
            "cycle_count": engine._cycle_count,
            "interval_seconds": engine._interval,
        }
    except Exception as exc:
        return {"error": str(exc)}


# ── Root ───────────────────────────────────────────────────────────

@app.get("/")
def root():
    return {
        "message": "AURA Enterprise API Gateway",
        "version": "3.0.0",
        "features": [
            "self-healing (UASR)",
            "self-evolving (Evolution Engine)",
            "pipeline monitoring (MonitorAgent)",
            "multi-agent DAG execution",
            "real-time streaming (SSE)",
        ],
    }


# ── Entrypoint ─────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        app,
        host=os.getenv("API_HOST", "0.0.0.0"),
        port=int(os.getenv("API_GATEWAY_PORT", "8000")),
    )
