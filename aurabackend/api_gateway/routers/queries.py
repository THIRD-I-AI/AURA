"""
Queries Router
===============
SQL execution, query validation/linting, query history,
dashboard stats, and job control endpoints.
"""

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

from api_gateway.routers.workspaces import (
    DEFAULT_WORKSPACE_ID,
    _request_tenant,
    current_workspace_id,
    tenant_from_workspace_id,
    tenant_upload_dir,
)
from connectors import ConnectorConfig, SourceType
from connectors.connect_failure import CONNECT_TIMEOUT_S, why_connect_failed
from insights_service import InsightsEngine
from safety import SQLSafetyValidator
from shared.cache import dashboard_cache, query_cache
from shared.circuit_breaker import get_breaker
from shared.connector_policy import open_connector
from shared.db_tls import build_ssl_context, effective_tls_mode
from shared.db_values import json_safe
from shared.error_handler import sanitize_error
from shared.exceptions import DatabaseError
from shared.logging_config import get_logger
from shared.public_routes import public_route
from shared.streaming_manager import TOPIC_QUERY, StreamEvent, streaming_manager

logger = get_logger("aura.api_gateway.queries")

router = APIRouter(tags=["Queries"])


# ── State stores ─────────────────────────────────────────────────────
#
# Sprint P-1 migrated query_history + saved_queries + share_tokens to
# Postgres-backed SQLAlchemy (see api_gateway/persistence.py). The
# remaining in-memory stores below are NOT in scope for P-1; they
# stay in-process for now and will be migrated in a follow-up sprint.

_dashboard_counters_lock = threading.Lock()
# Per workspace (BUG-329): this was one pair of numbers for the whole process, and
# GET /dashboard/stats returned it as the caller's own -- every tenant saw the sum of
# all tenants' chat queries and returned rows.
_dashboard_counters: Dict[str, Dict[str, int]] = {}


# Cross-router shims: dashboards.py and lineage.py used to import
# ``_saved_queries_store`` + ``_saved_queries_lock`` directly. They
# now call ``persistence.list_saved_queries(...)`` instead — the
# legacy attribute names below are kept as no-op aliases (an empty
# list + a re-entrant Lock) so any straggling imports don't blow up
# at startup. NEW code MUST use the persistence module directly.
import threading as _threading_compat

_saved_queries_lock = _threading_compat.Lock()
_saved_queries_store: List[Dict[str, Any]] = []
_share_tokens_lock = _threading_compat.Lock()
_share_tokens_store: Dict[str, str] = {}

# ── Saved-query schedule run history — keyed by saved-query id ────────
_saved_query_runs_lock = threading.Lock()
_saved_query_runs_store: Dict[str, List[Dict[str, Any]]] = {}
_SAVED_QUERY_RUN_RETENTION = 50  # per saved query

# ── Scheduler background task (in-process ticker) ─────────────────────
_scheduler_task: Optional[asyncio.Task] = None
_scheduler_stop: Optional[asyncio.Event] = None
_SCHEDULER_INTERVAL_SEC = 30


def _utcnow() -> datetime:
    """The scheduler's clock; tests replace it to move time."""
    return datetime.now(timezone.utc)


# ── Freshness (ADR-002 phase 2a item 4) ───────────────────────────────
# The upper bound between two slots of each interval. A slot is late once
# now > reference + period + grace, so it can only fire after the real slot plus grace.
_SCHEDULE_PERIODS = {
    "hourly": timedelta(hours=1),
    "daily": timedelta(days=1),
    "weekly": timedelta(days=7),
}
_MIN_FRESHNESS_GRACE = timedelta(minutes=5)


def _freshness_grace(period: timedelta) -> timedelta:
    return max(period / 2, _MIN_FRESHNESS_GRACE)


# ── PostgreSQL connection pool registry (finding #6) ──────────────────
# One asyncpg pool per unique DB config, shared across all requests so
# connect()/disconnect() overhead (full pool creation) is paid once at
# cold-start instead of on every POST /execute/query call.
# Pools are closed in the lifespan teardown via close_all_pg_pools().

_pg_pool_registry_lock = threading.Lock()
# coords_key -> list of (password, pool) -- see _pg_pool_key/_get_or_create_pg_pool.
_pg_pool_registry: Dict[str, List[Any]] = {}
# Pools in least- to most-recently-used order (BUG-380); guarded by the same lock.
_pg_pool_lru: List[Any] = []


def _pg_pool_key(config: "ConnectorConfig") -> str:
    """Deterministic registry key from connection coordinates ONLY --
    deliberately excludes the password (a fast hash of password data trips
    CodeQL's weak-password-hashing flag, and this key is never used to
    authenticate anyone). Actual password verification before reuse
    happens in `_get_or_create_pg_pool` via a constant-time comparison,
    not via this key -- see BUG-050.
    """
    return hashlib.sha256(
        json.dumps(
            {
                "host": config.host,
                "port": config.port,
                "database": config.database,
                "username": config.username,
                # BUG-679: a request that asks for encryption, or another certificate check, gets a pool
                # opened that way. (The client key is not needed: open_connector refuses one that does
                # not belong to the certificate.)
                "tls": [effective_tls_mode(config.tls_mode, config.ssl), config.tls_server_name,
                        config.tls_ca_pem, config.tls_client_cert_pem],
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()


async def _get_or_create_pg_pool(config: "ConnectorConfig") -> Any:
    """Return the cached asyncpg pool for *config* or create one.

    BUG-050: pools used to be cached purely by connection coordinates
    (host/port/database/username), on the assumption that the same
    coordinates always mean the same password. In a multi-tenant gateway
    that's false -- any caller who merely knew another tenant's
    coordinates was handed that tenant's already-authenticated pool
    regardless of the password they presented, a full auth bypass.

    Fixed by keeping multiple (password, pool) entries per coordinate
    key and requiring the presented password to constant-time-match a
    stored one before a pool is reused. A wrong/blank password never
    matches, so `asyncpg.create_pool` runs for real and fails naturally
    against the actual server instead of silently reusing another
    caller's connection.
    """
    import asyncpg

    key = _pg_pool_key(config)
    presented = config.password or ""
    with _pg_pool_registry_lock:
        for stored_password, pool in _pg_pool_registry.get(key, []):
            if hmac.compare_digest(stored_password, presented):
                _pg_pool_lru.remove(pool)
                _pg_pool_lru.append(pool)
                return pool

    ssl_ctx = await asyncio.to_thread(build_ssl_context, config)
    try:
        pool = await asyncpg.create_pool(
            timeout=CONNECT_TIMEOUT_S,
            ssl=ssl_ctx,
            user=config.username or "postgres",
            password=presented,
            database=config.database or "postgres",
            host=config.host or "localhost",
            port=config.port or 5432,
            min_size=1,
            max_size=int(os.getenv("DB_POOL_SIZE", "10")),
        )
    except Exception as exc:
        raise DatabaseError(why_connect_failed(exc, encrypted=ssl_ctx is not None)) from exc
    with _pg_pool_registry_lock:
        entries = _pg_pool_registry.setdefault(key, [])
        for stored_password, existing_pool in entries:
            if hmac.compare_digest(stored_password, presented):
                # Lost the creation race — discard the duplicate.
                dup, pool = pool, existing_pool
                break
        else:
            entries.append((presented, pool))
            _pg_pool_lru.append(pool)
            dup = None
        # BUG-380: every new (host, database, user, password) kept a live pool for the
        # life of the process, so a caller looping over fresh credentials against a
        # permissive server exhausted the worker's sockets and memory. Keep at most
        # AURA_PG_POOL_MAX pools and close the least recently used.
        evicted = []
        while len(_pg_pool_lru) > _max_pg_pools():
            old = _pg_pool_lru.pop(0)
            for k, items in list(_pg_pool_registry.items()):
                items[:] = [(pw, p) for pw, p in items if p is not old]
                if not items:
                    del _pg_pool_registry[k]
            evicted.append(old)
    if dup is not None:
        await dup.close()
    for old in evicted:
        await old.close()
    return pool


def _max_pg_pools() -> int:
    try:
        return max(1, int(os.getenv("AURA_PG_POOL_MAX", "16")))
    except ValueError:
        return 16


async def close_all_pg_pools() -> None:
    """Close all pooled connections — called from lifespan teardown."""
    with _pg_pool_registry_lock:
        pools = [pool for entries in _pg_pool_registry.values() for _password, pool in entries]
        _pg_pool_registry.clear()
        _pg_pool_lru.clear()
    for pool in pools:
        try:
            await pool.close()
        except Exception:
            pass


# Re-use the connections store from the connections router


async def track_query(prompt: str, sql: str, q_status: str, rows: int, execution_time_ms: float, workspace_id: str):
    """Record a query execution — called by chat router too.

    Sprint P-1: persists to the gateway's SQLAlchemy ``gateway_query_history``
    table (capped at 200 globally) so history survives a process restart
    and is shared across replicas. Dashboard counters stay in-process
    for now (a separate Sprint P-2 will migrate them when they actually
    need to scale)."""
    from api_gateway import persistence
    record = {
        "id": f"q_{int(datetime.now().timestamp() * 1000)}",
        "workspace_id": workspace_id,
        "prompt": prompt,
        "sql": sql,
        "status": q_status,
        "rows": rows,
        "executionTime": round(execution_time_ms, 1),
        "timestamp": datetime.now().isoformat(),
    }
    try:
        await persistence.insert_query_history(record)
    except Exception as exc:
        # Tracking is best-effort — never break the calling endpoint
        # because the history table is briefly unavailable.
        logger.warning("track_query persist failed (non-fatal): %s", exc)
    with _dashboard_counters_lock:
        counters = _dashboard_counters.setdefault(workspace_id, {"total_rows": 0, "queries_run": 0})
        counters["queries_run"] += 1
        if q_status == "success":
            counters["total_rows"] += rows


# ── Models ───────────────────────────────────────────────────────────

class _ChatExecuteRequest(BaseModel):
    sql: str
    connection_id: Optional[str] = None


class ValidateQueryRequest(BaseModel):
    query: str
    dry_run_mode: bool = False
    max_rows: int = 10000


class ValidateQueryResponse(BaseModel):
    is_valid: bool
    risk_level: str
    warnings: List[str]
    errors: List[str]
    suggested_query: Optional[str]
    row_count_estimate: int
    estimated_execution_ms: Optional[float]


class ExecuteQueryRequest(BaseModel):
    query: str
    connector_type: str
    connector_config: Dict[str, Any]
    dry_run: bool = False


class ExecuteQueryResponse(BaseModel):
    # Optional fields need a default: in pydantic v2 `Optional[...]` alone is still
    # required, and the success path never sets `error` -- so building the success
    # response raised, the handler's broad except caught it, and every successful
    # query was reported as success=False.
    success: bool
    data: Optional[List[Dict[str, Any]]] = None
    rows: int
    columns: List[str]
    insights: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    execution_time_ms: float


class QueryRequest(BaseModel):
    session_id: str
    prompt: str
    context: Optional[str] = None


# ── Execute endpoints ────────────────────────────────────────────────

def _max_result_rows() -> int:
    """Row cap for SQL run against a tenant's uploaded data (BUG-228). The validator
    already told callers results "will be truncated to 10000", but both paths used
    fetchall(), so one SELECT over a big upload materialised every row in the single
    uvicorn worker's memory and serialised it into one JSON response."""
    try:
        return max(1, int(os.getenv("AURA_QUERY_MAX_ROWS", "10000")))
    except ValueError:
        return 10000


def _fetch_capped(cur) -> tuple:
    """(columns, rows, truncated) -- reads at most cap+1 rows to detect truncation."""
    cap = _max_result_rows()
    rows = cur.fetchmany(cap + 1)
    return [d[0] for d in cur.description], json_safe(rows[:cap]), len(rows) > cap


def _forwarded_auth(request: Request) -> Dict[str, str]:
    """The caller's Authorization header, for an upstream service that enforces JWT."""
    auth = request.headers.get("authorization")
    return {"Authorization": auth} if auth else {}


def _upstream_http_error(exc: httpx.HTTPStatusError, service: str) -> HTTPException:
    """BUG-236: keep the upstream status instead of collapsing it into HTTP 200.

    A 4xx is the caller's to act on (401 -> sign in again, 403, 404, 422) and is passed
    through; anything else is our dependency failing -> 502. The upstream body is logged,
    never proxied: only a string `detail` from a JSON error body is shown.
    """
    status = exc.response.status_code
    logger.error("%s returned HTTP %s: %s", service, status, exc.response.text[:500])
    detail = f"{service} returned an error"
    if 400 <= status < 500:
        try:
            upstream = exc.response.json().get("detail")
            if isinstance(upstream, str) and upstream:
                detail = upstream
        except Exception:
            pass
        return HTTPException(status_code=status, detail=detail)
    return HTTPException(status_code=502, detail=detail)


@router.post("/execute")
async def execute_for_chat(req: _ChatExecuteRequest, request: Request):
    """Execute SQL from the chat interface.

    • If *connection_id* is provided, proxy to the execution sandbox.
    • Otherwise, run against uploaded files via DuckDB.
    """
    start = time.perf_counter()
    sql = req.sql.strip()
    if not sql:
        raise HTTPException(status_code=400, detail="SQL query is required")

    # Safety gate
    validator = SQLSafetyValidator()
    validation = validator.validate(sql)
    if not validation.is_valid:
        raise HTTPException(status_code=400, detail=f"Query blocked: {validation.errors}")

    # If there's a connection_id, proxy to the sandbox
    if req.connection_id:
        # BUG-431: this read EXECUTION_SANDBOX_URL, which no deployment sets -- the
        # gateway is given AURA_SANDBOX_URL -- so it always called its own localhost.
        sandbox_url = os.getenv("AURA_SANDBOX_URL", "http://localhost:8003")
        workspace_id = current_workspace_id(request)
        job_id = f"chat-{int(time.time()*1000)}"
        payload = {
            "job_id": job_id,
            "sql": sql,
            "connection_id": req.connection_id,
            "approved": True,
            "limit": int(os.getenv("DEFAULT_QUERY_LIMIT", "1000")),
        }
        breaker = get_breaker("execution_sandbox")
        await streaming_manager.publish_progress(TOPIC_QUERY, job_id, "Sending to execution sandbox", 0.2, workspace_id=workspace_id)
        try:
            # BUG-236: the sandbox enforces JWT; without the caller's bearer every call 401s.
            async with httpx.AsyncClient(timeout=30.0, headers=_forwarded_auth(request)) as client:
                resp = await breaker.call(
                    client.post(f"{sandbox_url}/execute_sql", json=payload),
                    fallback=None,
                )
            if resp is None:
                await streaming_manager.publish_error(TOPIC_QUERY, job_id, "Execution sandbox unavailable", workspace_id=workspace_id)
                return {"success": False, "error": "Execution sandbox unavailable (circuit open)", "data": [], "columns": []}
            resp.raise_for_status()
            data = resp.json()
            columns = data.get("columns", [])
            rows = data.get("rows", [])
            records = [dict(zip(columns, row)) for row in rows]
            elapsed = (time.perf_counter() - start) * 1000
            await streaming_manager.publish_complete(TOPIC_QUERY, job_id, {"rows": len(records), "execution_time_ms": round(elapsed, 1)}, workspace_id=workspace_id)
            return {
                "success": True, "data": records, "columns": columns,
                "row_count": len(records), "execution_time_ms": round(elapsed, 1),
                "chart_spec": data.get("chart_spec"),
            }
        except httpx.HTTPStatusError as exc:
            http_error = _upstream_http_error(exc, "Execution sandbox")
            await streaming_manager.publish_error(TOPIC_QUERY, job_id, str(http_error.detail), workspace_id=workspace_id)
            raise http_error
        except Exception as exc:
            safe_message = sanitize_error(exc, logger=logger, context=f"query execute job={job_id}")
            await streaming_manager.publish_error(TOPIC_QUERY, job_id, safe_message, workspace_id=workspace_id)
            return {"success": False, "error": safe_message, "data": [], "columns": []}

    # No connection: execute against uploaded files via DuckDB
    try:
        import pathlib

        from shared.data_utils import build_schema_context_cached
        from shared.duckdb_factory import lock_down_connection, new_connection

        # upload_dirs kept for compute_schema_fingerprint / refresh_schema_context
        # (dir-path based, graceful no-op in s3 mode when dir is empty).
        upload_dirs = [pathlib.Path(tenant_upload_dir(request))]
        tenant = _request_tenant(request)

        con = new_connection()
        # Sprint P-2b: load files into DuckDB without LLM inference so
        # we never block a query on a potentially slow LLM call. The
        # enriched context (with use_llm=True) is built in a background
        # task after upload and persisted in gateway_schema_context; if
        # no cached context exists yet we kick off a rebuild here.
        await build_schema_context_cached(con, tenant, use_llm=False)
        lock_down_connection(con)  # BUG-196: caller-supplied SQL runs next
        from api_gateway import persistence as _gw_persistence
        _fp = _gw_persistence.compute_schema_fingerprint(
            [str(d) for d in upload_dirs]
        )
        if _fp and not await _gw_persistence.get_schema_context(_fp):
            from shared.tasks import fire_and_forget
            fire_and_forget(
                _gw_persistence.refresh_schema_context([str(d) for d in upload_dirs]),
                name="schema-ctx-refresh",
            )

        def _run_sql() -> tuple:
            return _fetch_capped(con.execute(sql))

        from shared.duckdb_factory import run_interruptible
        columns, rows, truncated = await run_interruptible(con, _run_sql)  # BUG-381
        records = [dict(zip(columns, row)) for row in rows]

        conclusion = None
        if records:
            from agents.base import AgentContext
            from agents.specialists.analysis_agent import AnalysisAgent
            agent = AnalysisAgent()
            ctx = AgentContext(
                user_prompt="Explain these executed SQL results conceptually.",
                task_description="Analyze the executed query results.",
                upstream_results={"t2": {"records": records}},
            )
            analysis_res = await agent.execute(ctx)
            if analysis_res.succeeded:
                conclusion = analysis_res.output.get("conclusion")

        elapsed = (time.perf_counter() - start) * 1000
        con.close()
        return {
            "success": True, "data": records, "columns": columns,
            "row_count": len(records), "execution_time_ms": round(elapsed, 1),
            "conclusion": conclusion, "truncated": truncated,
        }
    except Exception as exc:
        return {"success": False, "error": sanitize_error(exc, logger=logger, context="duckdb query execute"), "data": [], "columns": []}


@router.post("/execute/query", response_model=ExecuteQueryResponse)
async def execute_query_with_insights(request: ExecuteQueryRequest):
    """Execute query with automatic insights generation."""
    try:
        validator = SQLSafetyValidator()
        validation = validator.validate(request.query)
        if not validation.is_valid:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Query validation failed: {validation.errors}")

        # BUG-225: an "embedded" connector (DuckDB, DuckDB-spatial, FAISS) runs on the
        # SERVER's own files at a path the caller chooses, with no tenant check and no
        # BUG-196 lockdown -- any user could open ':memory:' and read_csv/glob/COPY every
        # tenant's uploads, or point `database` at another tenant's .duckdb. This route
        # is for querying an external database; tenant files are queried via /execute.
        from connectors.registry import get_connector
        spec = get_connector(request.connector_type)
        if spec is not None and spec.kind == "embedded":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Connector type '{request.connector_type}' runs on server-local files and "
                       "cannot be queried through /execute/query; use /execute for uploaded data.",
            )
        connector_config = ConnectorConfig(source_type=SourceType(request.connector_type), name=f"exec-{request.connector_type}", **request.connector_config)
        # BUG-377: the BUG-367 host check covered only the /connectors and /connections
        # routes; this one connected to private/loopback (and empty -> localhost) hosts.
        from api_gateway.routers.connections import _check_network_host
        await _check_network_host(request.connector_type, connector_config.host)
        # files_root=None: embedded (server-file) types were refused above.
        connector = await open_connector(request.connector_type, connector_config, files_root=None)
        if connector is None:
            raise ValueError(f"Unknown or unavailable connector type: {request.connector_type}")

        # BUG-470: connect() reports failure by returning False and execute_query by
        # returning [], so a wrong password or a bad statement came back as
        # success:true with 0 rows (BUG-439 fixed only the connectors service route).
        import inspect

        async def _run_query() -> List[Dict[str, Any]]:
            if "raise_errors" in inspect.signature(connector.execute_query).parameters:
                return await connector.execute_query(request.query, raise_errors=True)
            return await connector.execute_query(request.query)

        start_time = time.perf_counter()
        if request.connector_type == "postgresql":
            # P-3 finding #6: reuse a long-lived pool — skip connect/disconnect
            # per call, which was destroying and recreating asyncpg's pool every
            # request.  The registry manages pool lifetime; lifespan tears down.
            connector.pool = await _get_or_create_pg_pool(connector_config)
            connector._is_connected = True
            results = await _run_query()
        else:
            if not await connector.connect():
                raise DatabaseError(connector.connect_error)
            try:
                results = await _run_query()
            finally:
                await connector.disconnect()
        execution_time = (time.perf_counter() - start_time) * 1000
        results = json_safe(results)

        conclusion = None
        if results:
            from agents.base import AgentContext
            from agents.specialists.analysis_agent import AnalysisAgent
            agent = AnalysisAgent()
            ctx = AgentContext(
                user_prompt="Explain these results conceptually.",
                task_description="Analyze the executed query results.",
                upstream_results={"t2": {"records": results}},
            )
            analysis_res = await agent.execute(ctx)
            if analysis_res.succeeded:
                conclusion = analysis_res.output.get("conclusion")

        columns = list(results[0].keys()) if results else []
        return ExecuteQueryResponse(
            success=True, data=results, rows=len(results), columns=columns,
            insights={"conclusion": conclusion} if conclusion else None,
            execution_time_ms=execution_time,
        )
    except HTTPException:
        raise
    except Exception as e:
        return ExecuteQueryResponse(success=False, data=None, rows=0, columns=[], error=sanitize_error(e, logger=logger, context="execute query with insights"), execution_time_ms=0)


@router.post("/generate_query")
async def generate_query_proxy(request: QueryRequest, http_request: Request) -> Dict[str, Any]:
    """Proxy query generation to orchestration service."""
    target_url = os.getenv("ORCHESTRATION_SERVICE_URL", "http://localhost:8006/v1/orchestrations/query")
    try:
        async with httpx.AsyncClient(timeout=20.0, headers=_forwarded_auth(http_request)) as client:
            response = await client.post(target_url, json=request.model_dump())
            response.raise_for_status()
            return response.json()
    except httpx.HTTPStatusError as http_exc:
        raise _upstream_http_error(http_exc, "Orchestration service")
    except Exception as exc:
        sanitize_error(exc, logger=logger, context="generate_query proxy")
        return {"status": "Error", "error_message": "Backend error", "final_query": "-- Error generating query"}


# ── Validation & Linting ─────────────────────────────────────────────

@router.post("/validate/query", response_model=ValidateQueryResponse)
async def validate_query(request: ValidateQueryRequest):
    """Validate SQL query for safety and performance."""
    validator = SQLSafetyValidator(max_rows=request.max_rows, dry_run_only=request.dry_run_mode)
    result = validator.validate(request.query)
    from safety import QueryPlanner
    exec_time, _ = QueryPlanner.estimate_execution_time(request.query)
    return ValidateQueryResponse(
        is_valid=result.is_valid, risk_level=result.risk_level.value,
        warnings=result.warnings, errors=result.errors,
        suggested_query=result.suggested_query,
        row_count_estimate=result.row_count_estimate,
        estimated_execution_ms=exec_time,
    )


@router.post("/lint/query")
async def lint_query(query: str):
    """Lint SQL query for style and optimization."""
    validator = SQLSafetyValidator()
    suggestions = validator.lint_query(query)
    return {
        "suggestions": suggestions,
        "suggested_query": validator.add_safety_limit(query) if "LIMIT" not in query.upper() else None,
    }


# ── Insights ─────────────────────────────────────────────────────────

@router.post("/analyze/results")
async def analyze_results(query: str, results: List[Dict[str, Any]], column_profiles: Optional[Dict[str, Any]] = None):
    """Generate insights from query results."""
    # BUG-375: the engine's statistics (exact-fraction stdev/median, sorts, pairwise
    # correlation) ran over every posted row inline on the single worker, and nothing
    # bounded the row count. Bounded like a query result, and run in a thread.
    if len(results) > _max_result_rows():
        raise HTTPException(
            status_code=413,
            detail=f"At most {_max_result_rows():,} result rows can be analyzed at once",
        )
    engine = InsightsEngine()
    return await asyncio.to_thread(engine.analyze, query, results, column_profiles)


# ── Query History ────────────────────────────────────────────────────

@router.get("/query-history")
async def get_query_history(request: Request, limit: int = 50, status_filter: Optional[str] = None):
    """Get server-side query history, scoped to the caller's workspace.
    Sprint P-1: persisted in SQLAlchemy, indexed newest-first on
    ``created_ts``."""
    from api_gateway import persistence
    wsid = current_workspace_id(request)
    records = await persistence.list_query_history(
        limit=limit, status_filter=status_filter, workspace_id=wsid,
    )
    return {"success": True, "queries": records, "total": len(records)}


# ── Saved-query (library) models ─────────────────────────────────────

class SavedQueryCreate(BaseModel):
    name: str
    sql: str
    prompt: Optional[str] = None
    starred: bool = False


class SavedQueryUpdate(BaseModel):
    name: Optional[str] = None
    starred: Optional[bool] = None


def _in_workspace(record: Dict[str, Any], wsid: str) -> bool:
    """Backfill-friendly workspace predicate — legacy records without a
    workspace_id tag are treated as belonging to the default workspace."""
    return (record.get("workspace_id") or DEFAULT_WORKSPACE_ID) == wsid


@router.get("/saved-queries")
async def list_saved_queries(request: Request):
    """Return saved queries for the caller's workspace, starred first
    then newest-first. Sprint P-1: backed by SQLAlchemy with a
    composite index on (workspace_id, starred DESC, created_ts DESC) —
    the ORDER BY is satisfied by the index, no in-memory sort needed."""
    from api_gateway import persistence
    wsid = current_workspace_id(request)
    records = await persistence.list_saved_queries(wsid)
    return {"success": True, "queries": records, "total": len(records)}


@router.post("/saved-queries")
async def create_saved_query(payload: SavedQueryCreate, request: Request):
    """Create a saved query in the caller's workspace. Sprint P-1:
    inserts into ``gateway_saved_queries`` and evicts beyond the
    500-per-workspace cap inside the same transaction."""
    from api_gateway import persistence
    name = payload.name.strip()
    sql = payload.sql.strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    if not sql:
        raise HTTPException(status_code=400, detail="sql is required")
    from shared.sql_expression_guard import reject_logging_sql
    try:
        reject_logging_sql(sql)  # BUG-598: stored SQL runs unvalidated on a locked connection later
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    wsid = current_workspace_id(request)
    ts = datetime.now()
    record = {
        # BUG-499: a millisecond timestamp on a global primary key made two
        # same-millisecond creates (any two tenants) collide into a 500.
        "id": f"sq_{uuid.uuid4().hex}",
        "workspace_id": wsid,
        "name": name,
        "sql": sql,
        "prompt": (payload.prompt or "").strip() or None,
        "starred": bool(payload.starred),
        "created_at": ts.isoformat(),
        "created_ts": ts.timestamp(),
        "updated_at": ts.isoformat(),
    }
    saved = await persistence.insert_saved_query(record)
    # P-2c: pre-compute table→query edges at write time so GET /lineage
    # reads the cache instead of re-parsing SQL on every request.
    from shared.tasks import fire_and_forget
    fire_and_forget(
        persistence.upsert_lineage_edges(saved["id"], wsid, sql),
        name=f"lineage-edges-{saved['id']}",
    )
    return {"success": True, "query": saved}


@router.patch("/saved-queries/{query_id}")
async def update_saved_query(query_id: str, payload: SavedQueryUpdate, request: Request):
    """Rename or toggle star on a saved query in the caller's workspace."""
    from api_gateway import persistence
    wsid = current_workspace_id(request)
    fields: Dict[str, Any] = {}
    if payload.name is not None:
        new_name = payload.name.strip()
        if not new_name:
            raise HTTPException(status_code=400, detail="name cannot be empty")
        fields["name"] = new_name
    if payload.starred is not None:
        fields["starred"] = bool(payload.starred)
    fields["updated_at"] = datetime.now().isoformat()
    updated = await persistence.update_saved_query(query_id, wsid, fields)
    if updated is None:
        raise HTTPException(status_code=404, detail="Saved query not found")
    return {"success": True, "query": updated}


@router.delete("/saved-queries/{query_id}")
async def delete_saved_query(query_id: str, request: Request):
    """Delete a saved query from the caller's workspace. The repository
    cascades token revocation inside the same transaction — O(log n)
    via the saved_query_id index instead of the legacy O(n) dict scan."""
    from api_gateway import persistence
    wsid = current_workspace_id(request)
    deleted = await persistence.delete_saved_query(query_id, wsid)
    if not deleted:
        raise HTTPException(status_code=404, detail="Saved query not found")
    return {"success": True, "id": query_id}


# ── Saved-query share tokens (public read-only) ─────────────────────

@router.post("/saved-queries/{query_id}/share")
async def create_share_link(query_id: str, request: Request):
    """Mint (or re-mint) a share token for a saved query. Idempotent —
    the repository returns the existing token if one already exists
    for this query_id (via the saved_query_id index, not an O(n) scan)."""
    from api_gateway import persistence
    wsid = current_workspace_id(request)
    if await persistence.get_saved_query(query_id, workspace_id=wsid) is None:
        raise HTTPException(status_code=404, detail="Saved query not found")
    token = await persistence.get_or_create_share_token(query_id)
    return {"success": True, "token": token, "query_id": query_id}


@router.delete("/saved-queries/{query_id}/share")
async def revoke_share_link(query_id: str, request: Request):
    """Revoke all share tokens pointing at this query — O(log n) via
    the saved_query_id index."""
    from api_gateway import persistence
    wsid = current_workspace_id(request)
    if await persistence.get_saved_query(query_id, workspace_id=wsid) is None:
        raise HTTPException(status_code=404, detail="Saved query not found")
    revoked = await persistence.revoke_share_tokens_for_query(query_id)
    return {"success": True, "query_id": query_id, "revoked": revoked}


@router.get("/public/saved-queries/{token}")
@public_route("read-only; gated by the unguessable, revocable share token in the path (BUG-432)")
async def read_shared_query(token: str):
    """Public read-only endpoint for a shared saved query.

    Intentionally bypasses the workspace header — anyone with the token
    sees the query's name, SQL, and prompt. No write paths are exposed.
    Sprint P-1: backed by indexed lookups; dangling tokens (whose
    query was deleted) are cleaned up on access."""
    from api_gateway import persistence
    query_id = await persistence.lookup_share_token(token)
    if query_id is None:
        raise HTTPException(status_code=404, detail="Share link is invalid or has been revoked")
    record = await persistence.get_saved_query(query_id, workspace_id=None)
    if record is None:
        # Dangling token — clean up.
        await persistence.revoke_one_share_token(token)
        raise HTTPException(status_code=404, detail="Shared query no longer exists")
    return {
        "success": True,
        "query": {
            "id": record["id"],
            "name": record.get("name"),
            "sql": record.get("sql"),
            "prompt": record.get("prompt"),
            "created_at": record.get("created_at"),
            "updated_at": record.get("updated_at"),
        },
    }


# ── Saved-query scheduling ──────────────────────────────────────────

class SavedQuerySchedule(BaseModel):
    interval: str = Field(..., description="hourly | daily | weekly")
    hour: int = Field(9, ge=0, le=23)
    minute: int = Field(0, ge=0, le=59)
    day_of_week: Optional[int] = Field(None, ge=0, le=6, description="0=Mon..6=Sun (weekly only)")
    enabled: bool = True


def _compute_next_run(schedule: Dict[str, Any], *, now: Optional[datetime] = None) -> Optional[str]:
    """Return ISO timestamp of next run in UTC, or None when disabled/invalid."""
    from datetime import timedelta, timezone
    if not schedule or not schedule.get("enabled", True):
        return None
    interval = schedule.get("interval")
    now = now or datetime.now(timezone.utc)
    hour = int(schedule.get("hour", 9))
    minute = int(schedule.get("minute", 0))
    if interval == "hourly":
        nxt = now.replace(minute=minute, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(hours=1)
        return nxt.isoformat()
    if interval == "daily":
        nxt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
        return nxt.isoformat()
    if interval == "weekly":
        # `or 0`: a weekly schedule saved without a day (allowed by the model and the
        # frontend type) carries day_of_week=None, and int(None) raised -- a 500.
        target_dow = int(schedule.get("day_of_week") or 0)  # 0 = Mon
        nxt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        delta_days = (target_dow - nxt.weekday()) % 7
        if delta_days == 0 and nxt <= now:
            delta_days = 7
        nxt += timedelta(days=delta_days)
        return nxt.isoformat()
    return None


@router.put("/saved-queries/{query_id}/schedule")
async def set_saved_query_schedule(query_id: str, payload: SavedQuerySchedule, request: Request):
    """Set or replace the schedule for a saved query."""
    from api_gateway import persistence
    if payload.interval not in ("hourly", "daily", "weekly"):
        raise HTTPException(status_code=400, detail="interval must be hourly | daily | weekly")
    schedule = payload.dict()
    next_run = _compute_next_run(schedule)
    wsid = current_workspace_id(request)
    updated = await persistence.update_saved_query(
        query_id, wsid,
        {
            "schedule": schedule,
            "next_run_at": next_run,
            # Restarts the freshness clock: a query re-enabled after a long pause has not
            # missed anything yet (ADR-002: zero false alarms).
            "schedule_set_at": _utcnow().isoformat(),
            "updated_at": datetime.now().isoformat(),
        },
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Saved query not found")
    return {"success": True, "query": updated}


@router.delete("/saved-queries/{query_id}/schedule")
async def clear_saved_query_schedule(query_id: str, request: Request):
    """Remove the schedule on a saved query."""
    from api_gateway import persistence
    wsid = current_workspace_id(request)
    updated = await persistence.update_saved_query(
        query_id, wsid,
        {
            "schedule": None,
            "next_run_at": None,
            "updated_at": datetime.now().isoformat(),
        },
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Saved query not found")
    return {"success": True, "query": updated}


@router.get("/saved-queries/{query_id}/runs")
async def list_saved_query_runs(query_id: str, request: Request, limit: int = 20):
    """Return recent scheduled runs (newest first) for a saved query.

    The runs store itself is out of scope for Sprint P-1 (still
    in-memory) — only the existence check uses persistence."""
    from api_gateway import persistence
    wsid = current_workspace_id(request)
    if await persistence.get_saved_query(query_id, workspace_id=wsid) is None:
        raise HTTPException(status_code=404, detail="Saved query not found")
    with _saved_query_runs_lock:
        runs = list(_saved_query_runs_store.get(query_id, []))
    return {"success": True, "runs": runs[:max(1, min(limit, 200))]}


SCHEDULED_QUERY_TIMEOUT_SECONDS = 120.0


async def _execute_saved_query_sql(sql: str, workspace_id: Optional[str] = None) -> Dict[str, Any]:
    """Run SQL against uploaded-file DuckDB. Mirrors the /execute/for-chat path.

    Kept minimal — no LLM analysis, no chart spec. Returns summary fields.

    ``workspace_id`` is the OWNING workspace of the saved query. It used to be
    hard-coded to None here, which slugs to "default": a scheduled query owned
    by any other workspace therefore loaded the default tenant's uploads, so it
    either ran against another org's data or failed on a table that exists only
    in its own. Every SavedQueryRow carries workspace_id, so the owner is known
    — thread it through rather than defaulting.
    """
    from shared.data_utils import build_schema_context_cached
    from shared.duckdb_factory import lock_down_connection, new_connection

    con = new_connection()
    try:
        # The storage tenant, not the workspace key: a query saved in a folder has
        # workspace_id "<tenant>::<folder>", whose slug is a bucket nothing was ever
        # uploaded to -- every run of it failed on a missing table.
        await build_schema_context_cached(con, tenant_from_workspace_id(workspace_id), use_llm=False)
        lock_down_connection(con)  # BUG-196: stored, unvalidated SQL runs next

        # BUG-598: SQL stored before the check existed must not reach the connection.
        from shared.sql_expression_guard import reject_logging_sql
        reject_logging_sql(sql)

        def _run() -> tuple:
            return _fetch_capped(con.execute(sql))

        start = time.perf_counter()
        # The scheduler awaits each due query in turn, so one that never finishes
        # stalled every tenant's schedules. wait_for alone would only abandon the
        # worker thread; interrupt() stops the query.
        try:
            columns, rows, truncated = await asyncio.wait_for(
                asyncio.to_thread(_run), SCHEDULED_QUERY_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            con.interrupt()
            raise TimeoutError(
                f"scheduled query ran for more than {SCHEDULED_QUERY_TIMEOUT_SECONDS:.0f} seconds and was stopped"
            ) from None
        elapsed = (time.perf_counter() - start) * 1000
        return {
            "success": True,
            "row_count": len(rows),
            "columns": columns,
            "execution_time_ms": round(elapsed, 1),
            "truncated": truncated,
        }
    finally:
        try:
            con.close()
        except Exception:
            pass


async def _record_run(query_id: str, entry: Dict[str, Any]) -> None:
    with _saved_query_runs_lock:
        runs = _saved_query_runs_store.setdefault(query_id, [])
        runs.insert(0, entry)
        if len(runs) > _SAVED_QUERY_RUN_RETENTION:
            del runs[_SAVED_QUERY_RUN_RETENTION:]


async def _scheduled_saved_queries() -> List[Dict[str, Any]]:
    """Every saved query that has a schedule, across all workspaces.

    Sprint P-1: pulls the candidate set from the DB instead of an
    in-memory list scan. For the current scale (< 500 per workspace)
    this is cheap; if scheduling grows we'll switch to a global SELECT
    with a WHERE on schedule JSON predicates."""
    from sqlalchemy import select

    from api_gateway import persistence
    async with persistence.session_scope() as s:
        rows = (await s.execute(
            select(persistence.SavedQueryRow).where(
                persistence.SavedQueryRow.schedule_json.is_not(None),
            ),
        )).scalars().all()
        return [persistence._row_to_saved_query_dict(r) for r in rows]


async def _run_scheduled_query(record: Dict[str, Any], trigger: Optional[str] = None) -> Dict[str, Any]:
    """Run one saved query, record it in the run history, and stamp the row."""
    from api_gateway import persistence
    query_id = record["id"]
    started = datetime.now().isoformat()
    try:
        result = await _execute_saved_query_sql(record.get("sql", ""), record.get("workspace_id"))
        entry = {
            "id": f"run_{int(time.time() * 1000)}",
            "started_at": started,
            "completed_at": datetime.now().isoformat(),
            "status": "success" if result.get("success") else "failed",
            "row_count": result.get("row_count", 0),
            "execution_time_ms": result.get("execution_time_ms", 0),
            "error": None,
        }
    except Exception as exc:  # noqa: BLE001
        logger.exception("Scheduled saved-query execution failed: %s", query_id)
        entry = {
            "id": f"run_{int(time.time() * 1000)}",
            "started_at": started,
            "completed_at": datetime.now().isoformat(),
            "status": "failed",
            "row_count": 0,
            "execution_time_ms": 0,
            "error": str(exc),
        }
    if trigger:
        entry["trigger"] = trigger
    await _record_run(query_id, entry)

    # BUG-471: next_run_at was already advanced by the claim; writing it again
    # from the pre-run schedule overwrote a schedule the user changed mid-run.
    fields: Dict[str, Any] = {
        "last_run_at": entry["completed_at"],
        "updated_at": datetime.now().isoformat(),
    }
    if entry["status"] == "success":
        # ADR-002 freshness reference, in UTC from the scheduler clock: last_run_at is
        # naive local time and moves on failed runs too.
        fields["last_success_at"] = _utcnow().isoformat()
    await persistence.update_saved_query(
        query_id, record.get("workspace_id") or DEFAULT_WORKSPACE_ID, fields,
    )
    return entry


async def _fire_due_saved_queries() -> None:
    """Fire every saved query whose next_run_at has passed."""
    from api_gateway import persistence
    now = _utcnow()
    due: List[Dict[str, Any]] = []
    for record in await _scheduled_saved_queries():
        schedule = record.get("schedule")
        if not schedule or not schedule.get("enabled", True):
            continue
        next_run_iso = record.get("next_run_at")
        if not next_run_iso:
            continue
        try:
            next_run = datetime.fromisoformat(next_run_iso)
        except ValueError:
            continue
        if next_run <= now:
            due.append(record)

    for record in due:
        # BUG-368: every uvicorn worker runs this tick (--workers 4 in prod), and
        # next_run_at only moved after the run finished, so a due query ran once per
        # worker. Claim it first; a worker that loses the race skips it.
        new_next = _compute_next_run(record.get("schedule") or {}, now=_utcnow())
        if not await persistence.claim_saved_query_run(record["id"], record["next_run_at"], new_next):
            continue
        await _run_scheduled_query(record)


def _parse_utc(value: Optional[str]) -> Optional[datetime]:
    """An aware timestamp, or None. The freshness columns are only ever written as aware
    UTC, so anything else is not a reference lateness can be proven from."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _latest_missed_slot(reference: datetime, period: timedelta, now: datetime) -> Optional[datetime]:
    """The latest slot reference + k*period (k >= 1) with now > slot + grace, or None."""
    overdue = now - reference - _freshness_grace(period)
    k = (overdue - timedelta(microseconds=1)) // period
    return reference + k * period if k >= 1 else None


async def _check_saved_query_freshness() -> None:
    """ADR-002 phase 2a item 4: mark a missed scheduled run late, alert, re-run it once.

    A slot is late when now > last success + interval + grace, so a query that keeps
    succeeding on time never alerts. A paused query, or one with no schedule, is never
    checked. Each missed slot is claimed in the database before anything happens, so
    the alert and the single re-run survive restarts and never repeat across workers.
    A crash between the claim and the re-run loses that re-run (at most once, never
    twice).
    """
    from api_gateway import persistence
    now = _utcnow()
    for record in await _scheduled_saved_queries():
        schedule = record.get("schedule")
        if not schedule or not schedule.get("enabled", True):
            continue
        period = _SCHEDULE_PERIODS.get(schedule.get("interval"))
        if period is None:
            continue
        query_id = record["id"]
        references = [t for t in (_parse_utc(record.get("last_success_at")),
                                  _parse_utc(record.get("schedule_set_at"))) if t is not None]
        if not references:
            await persistence.start_freshness_clock(query_id, now.isoformat())
            continue
        slot = _latest_missed_slot(max(references), period, now)
        if slot is None:
            continue
        previous = record.get("late_slot_at")
        previous_slot = _parse_utc(previous)
        if previous_slot is not None and previous_slot >= slot:
            continue
        if not await persistence.claim_late_slot(query_id, previous, slot.isoformat()):
            continue

        deadline = slot + _freshness_grace(period)
        late = {
            "saved_query_id": query_id,
            "name": record.get("name"),
            "interval": schedule.get("interval"),
            "slot": slot.isoformat(),
            "deadline": deadline.isoformat(),
            "last_success_at": record.get("last_success_at"),
            "detected_at": now.isoformat(),
        }
        logger.warning("Scheduled saved query %s is late: slot %s passed its deadline %s",
                       query_id, late["slot"], late["deadline"])
        await _record_run(query_id, {
            "id": f"late_{int(time.time() * 1000)}",
            "started_at": now.isoformat(),
            "completed_at": now.isoformat(),
            "status": "late",
            "row_count": 0,
            "execution_time_ms": 0,
            "error": f"no successful run by {late['deadline']}",
            "slot": late["slot"],
            "deadline": late["deadline"],
        })
        # workspace_id is NOT NULL on the row and must stay set on the event: the bus and
        # the webhook dispatcher treat an untenanted event as everyone's (BUG-309).
        await streaming_manager.publish(StreamEvent(
            topic=f"{TOPIC_QUERY}:{query_id}",
            event_type="late",
            payload=late,
            workspace_id=record["workspace_id"],
        ))
        await _run_scheduled_query(record, trigger="freshness_rerun")


async def _scheduler_loop(stop: asyncio.Event) -> None:
    logger.info("Saved-query scheduler started (interval=%ss)", _SCHEDULER_INTERVAL_SEC)
    while not stop.is_set():
        try:
            await _fire_due_saved_queries()
        except Exception:
            logger.exception("Saved-query scheduler tick failed")
        # After firing due runs, so a catch-up run that succeeds is not reported late.
        try:
            await _check_saved_query_freshness()
        except Exception:
            logger.exception("Saved-query freshness check failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=_SCHEDULER_INTERVAL_SEC)
        except asyncio.TimeoutError:
            continue
    logger.info("Saved-query scheduler stopped")


async def start_saved_query_scheduler() -> None:
    global _scheduler_task, _scheduler_stop
    if _scheduler_task is not None and not _scheduler_task.done():
        return
    _scheduler_stop = asyncio.Event()
    _scheduler_task = asyncio.create_task(_scheduler_loop(_scheduler_stop))


async def stop_saved_query_scheduler() -> None:
    global _scheduler_task, _scheduler_stop
    if _scheduler_stop is not None:
        _scheduler_stop.set()
    if _scheduler_task is not None:
        try:
            await asyncio.wait_for(_scheduler_task, timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            _scheduler_task.cancel()
    _scheduler_task = None
    _scheduler_stop = None


class QueryHistoryRecord(BaseModel):
    """BUG-233: the body used to be an unvalidated dict and the client chose the row's
    primary key (`id`) and timestamp -- an over-long id broke the String(64) column and a
    reused id was a 500. Both are server-generated now; the rest is bounded."""
    prompt: str = Field("", max_length=10_000)
    sql: str = Field("", max_length=100_000)
    status: str = Field("success", max_length=32)
    rows: int = Field(0, ge=0)
    executionTime: float = Field(0.0, ge=0)


@router.post("/query-history")
async def save_query_history(payload: QueryHistoryRecord, request: Request):
    """Save a query execution record, stamped with the caller's own
    workspace. Sprint P-1: backed by ``gateway_query_history`` with the
    200-row cap enforced inside the persistence layer.

    ``workspace_id`` is derived from the verified caller identity, never
    from the client payload — a client-supplied tenant field would let a
    caller write an entry into another tenant's history."""
    from api_gateway import persistence
    wsid = current_workspace_id(request)
    record = {
        "id": f"q_{uuid.uuid4().hex}",
        "workspace_id": wsid,
        "prompt": payload.prompt, "sql": payload.sql,
        "status": payload.status, "rows": payload.rows,
        "executionTime": payload.executionTime,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    await persistence.insert_query_history(record)
    return {"success": True, "id": record["id"]}


# ── LLM cost / token stats ───────────────────────────────────────────

@router.get("/llm-stats")
async def get_llm_stats(request: Request):
    """Snapshot of cumulative LLM token usage by provider/model/kind.

    Reads directly from the in-process Prometheus Counter so the dashboard
    works without a Prometheus server. ``available=False`` means the
    prometheus-client dep isn't installed in this environment, or the caller
    is not allowed to see platform-wide usage.
    """
    # BUG-515: the counter is process-global (labels provider/model/kind, no
    # tenant), so it is every tenant's usage. Only an admin may see it; any
    # other verified caller gets the "unavailable" shape instead of another
    # org's activity volume and model choices.
    user = getattr(request.state, "user", None)
    if isinstance(user, dict) and user.get("role") != "admin":
        return {"available": False, "rows": [],
                "totals": {"prompt": 0.0, "completion": 0.0, "cached_completion": 0.0}}
    from shared.observability import llm_token_breakdown
    return llm_token_breakdown()


# ── Dashboard Stats ──────────────────────────────────────────────────

def _list_tracked_files(upload_dir: Path, tracked_exts: set) -> List[Path]:
    """Blocking readdir + per-entry stat; run via asyncio.to_thread so it
    never runs directly on the event loop (single-uvicorn-worker deployment)."""
    if not upload_dir.exists():
        return []
    return [p for p in upload_dir.iterdir()
            if p.is_file() and p.suffix.lower() in tracked_exts]


@router.get("/dashboard/stats")
async def get_dashboard_stats(request: Request):
    """Real-time dashboard statistics, scoped to the caller's workspace.

    ``file_sources`` is read DIRECTLY from the caller's per-tenant upload
    dir (the same dir GET /files lists), so the Overview count is always
    consistent with the file list and immune to the global metadata cache
    (and to internal cache dirs like .aura_header_cache that sit beside the
    workspace folders).

    Row counts (the expensive part) come from the ``gateway_file_metadata``
    cache, filtered to this tenant's files. The cache is populated on upload
    + a 60s tick; on a cold/stale cache this endpoint indexes the tenant
    dir synchronously (index_file_metadata offloads the COUNT(*) to a worker
    thread, so awaiting blocks only this request, not the event loop)."""
    from api_gateway import persistence
    from api_gateway.routers.workspaces import (
        current_workspace_id,
        tenant_upload_dir,
    )

    workspace = current_workspace_id(request)
    cache_key = f"dashboard:stats:{workspace}"
    cached = await dashboard_cache.get(cache_key)
    if cached is not None:
        return cached

    _tracked = {".csv", ".json", ".parquet", ".xlsx", ".xls"}
    file_count = 0
    total_file_rows = 0
    try:
        upload_dir = Path(tenant_upload_dir(request))
        on_disk = await asyncio.to_thread(_list_tracked_files, upload_dir, _tracked)
        file_count = len(on_disk)
        if on_disk:
            meta = {r["file_path"]: r["row_count"]
                    for r in await persistence.list_file_metadata()}
            # Cold/stale cache: index this tenant's dir synchronously so
            # total_rows is correct on the first request, not after a tick.
            if any(str(p.resolve()) not in meta for p in on_disk):
                await persistence.refresh_stale_file_metadata(str(upload_dir))
                meta = {r["file_path"]: r["row_count"]
                        for r in await persistence.list_file_metadata()}
            total_file_rows = sum(meta.get(str(p.resolve()), 0) for p in on_disk)
    except Exception as exc:
        logger.warning("dashboard stats file scan failed (non-fatal): %s", exc)

    # Workspace-scoped, like every other figure this endpoint reports. It used
    # to count the global connections dict, so one org's "total connections"
    # silently included every other org's — the same cross-tenant leak the
    # /connections listing had, just expressed as a number.
    _conns = await persistence.list_connections(current_workspace_id(request))
    active_conns = sum(1 for c in _conns if c.get("is_active"))
    total_conns = len(_conns)
    with _dashboard_counters_lock:
        counters = _dashboard_counters.get(workspace, {})
        queries_run = counters.get("queries_run", 0)
        tracked_rows = counters.get("total_rows", 0)

    result = {
        "total_rows": total_file_rows + tracked_rows,
        "active_sources": file_count + active_conns,
        "total_connections": total_conns,
        "file_sources": file_count,
        "queries_run": queries_run,
        "system_health": "healthy",
        "uptime_percentage": 99.9,
    }
    await dashboard_cache.set(cache_key, result)
    return result


# ── Job Control ──────────────────────────────────────────────────────

# These two used to read a module-level `_jobs_store` that NOTHING in the
# backend ever wrote to — verified repo-wide: the name appeared only in its own
# declaration and these two lookups. So `job` was always None and both handlers
# fell through to an unconditional {"success": true}, reporting that a job had
# been approved or cancelled when no such job existed and no action was taken.
#
# On an audit platform that is close to the worst possible failure mode: a
# human-approval gate that answers "approved" to anything, including a job id
# that was never real. A caller cannot tell a genuine approval from a
# fabricated one, and the fabricated one is indistinguishable in a log.
#
# There is no store to consult, so the honest answer is 404. The routes are kept
# rather than deleted so the published OpenAPI contract and the generated SDKs
# stay valid. If job control is implemented later it belongs on the durable,
# tenant-scoped persistence layer — and it must check ownership, which these
# never did either.

@router.post("/jobs/{job_id}/approve")
async def approve_job(job_id: str):
    """Approve a pending job for execution."""
    raise HTTPException(
        status_code=404,
        detail=f"No job '{job_id}'. Job approval is not backed by a store; "
               "it never approved anything.",
    )


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str):
    """Cancel a pending or running job."""
    raise HTTPException(
        status_code=404,
        detail=f"No job '{job_id}'. Job cancellation is not backed by a store; "
               "it never cancelled anything.",
    )
