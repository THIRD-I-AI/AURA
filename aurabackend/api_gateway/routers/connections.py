"""
Connections Router
===================
Database connection CRUD, testing, schema introspection, and connector proxies.
"""

import asyncio
import contextlib
import hashlib
import inspect
import io
import json
import os
import re
import uuid as _uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from api_gateway import persistence
from api_gateway.routers.workspaces import _request_tenant, current_workspace_id
from connectors import (
    ConnectorConfig,
    SourceType,
    available_connectors,
    get_connector,
)
from shared.connector_policy import (
    SERVER_FILE_CONNECTORS,
    ConnectorPolicyError,
    confine_file_paths,
    open_connector,
    require_allowed_host,
)
from shared.db_values import arrow_column, json_safe, text_column
from shared.error_handler import sanitize_error
from shared.exceptions import AuraError
from shared.logging_config import get_logger

logger = get_logger("aura.api_gateway.connections")

router = APIRouter(tags=["Connections"])


# ── In-memory store ──────────────────────────────────────────────────

# Connections live in the gateway persistence layer (persistence.ConnectionRow),
# workspace-scoped, with the password encrypted at rest. The module-level dict
# that used to hold them had NO tenant filter, so GET /connections returned
# every organisation's connections to any caller — and it discarded the
# password outright, so nothing stored here could ever authenticate.


# Connector types that open a file on the SERVER at a path taken from the config.
_SERVER_FILE_CONNECTORS = SERVER_FILE_CONNECTORS


def _tenant_files_root(http_request: Request) -> Optional[str]:
    """The caller's own upload directory, or None when the active storage backend has
    no local directory (S3): then a server-file connector may only use ':memory:'."""
    from shared.storage import get_storage_backend
    from shared.storage.local import LocalBackend

    backend = get_storage_backend()
    if not isinstance(backend, LocalBackend):
        return None
    return os.path.realpath(backend.tenant_dir(_request_tenant(http_request)))


def _confine_server_file_paths(conn_type: str, config: ConnectorConfig, http_request: Request) -> None:
    """BUG-232 / BUG-357: a DuckDB/FAISS config names a path on the gateway's own disk.
    Allow ':memory:' or a path inside the caller's own upload directory, rewritten to
    the resolved absolute path. The rule itself lives in shared.connector_policy."""
    try:
        confine_file_paths(conn_type, config, _tenant_files_root(http_request))
    except ConnectorPolicyError as exc:
        raise HTTPException(status_code=400, detail=str(exc))




async def _check_network_host(conn_type: str, host: Optional[str]) -> None:
    """BUG-367: refuse a database host that is, or resolves to, a loopback, private,
    link-local or otherwise non-public address -- and an empty one, which the drivers
    turn into the gateway's own localhost. A deployment whose databases do live on a
    private network opts in with AURA_CONNECTORS_ALLOW_PRIVATE_HOSTS=true. The rule
    itself lives in shared.connector_policy."""
    try:
        await require_allowed_host(conn_type, host)
    except ConnectorPolicyError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


async def _make_connector(conn_type: str, config: ConnectorConfig, http_request: Request):
    """Open a connector through the one guarded door (shared.connector_policy).

    DB-agnostic: any connector registered with a ``factory`` -- built-in or a
    third-party ``aura.connectors`` entry-point plugin -- is built the same way.
    Server-local file connectors are confined to the caller's uploads first, and
    network ones to public hosts.
    """
    try:
        return await open_connector(conn_type, config, files_root=_tenant_files_root(http_request))
    except ConnectorPolicyError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ── Models ───────────────────────────────────────────────────────────

# Settings that have their own columns. Any other field a connector declares
# (BigQuery's project/credentials, FAISS's dimension, ...) travels in `extra` and
# is stored as one encrypted blob (BUG-170; before that it was rejected, BUG-165).
_STORABLE_CONNECTION_FIELDS = frozenset({"host", "port", "database", "username", "password", "ssl"})


_MAX_EXTRA_BYTES = 64 * 1024


def _validated_extra(spec: Any, extra: Dict[str, Any]) -> Dict[str, Any]:
    """Check connector-specific settings against the connector's declared fields.

    Unknown keys are rejected (they would be stored and never read), required
    settings that have no dedicated column must be present, and credentials_json
    must be a JSON object. Nothing about the values is echoed back in errors.
    """
    declared = {f.key for f in spec.fields} - _STORABLE_CONNECTION_FIELDS
    unknown = sorted(set(extra) - declared)
    if unknown:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error": f"Unknown settings for connector '{spec.id}'.", "unsupported_fields": unknown},
        )
    missing = sorted(
        f.key for f in spec.fields
        if f.required and f.key not in _STORABLE_CONNECTION_FIELDS and extra.get(f.key) in (None, "", {})
    )
    if missing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error": f"Connector '{spec.id}' requires these settings.", "missing_fields": missing},
        )
    too_large = HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail={"error": "Connector settings are too large."})
    if "credentials_json" in extra:
        raw = extra["credentials_json"]
        # Size first: it is the cheap bound that keeps the parse below from being fed
        # something huge. RecursionError (a deeply nested document, BUG-174) is not a
        # ValueError, so it must be caught by name or it escapes as a 500.
        if isinstance(raw, str) and len(raw) > _MAX_EXTRA_BYTES:
            raise too_large
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, RecursionError):
            parsed = None
        if not isinstance(parsed, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"error": "credentials_json must be a JSON object."},
            )
        extra = {**extra, "credentials_json": parsed}
    try:
        size = len(json.dumps(extra))
    except (TypeError, ValueError, RecursionError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail={"error": "Connector settings must be plain JSON values."})
    if size > _MAX_EXTRA_BYTES:
        raise too_large
    return extra


_TLS_FIELDS = ("tls_mode", "tls_ca_pem", "tls_client_cert_pem", "tls_client_key_pem")


def _stored_connector_config(conn: Dict[str, Any], password: Optional[str], extra: Dict[str, Any]) -> ConnectorConfig:
    """ConnectorConfig for a saved connection, including its decrypted extra settings."""
    extra = dict(extra)
    credentials = extra.pop("credentials_json", None)
    # BigQuery reads config.database as the DATASET; the project stays in extra_params as
    # `project_id`. This used to put the project id into `database`, so a saved BigQuery
    # connection queried <project>.<PROJECT>.<table> (BUG-201).
    database = conn.get("database") or extra.pop("dataset", None) or ""
    # ADR-001 / BUG-560: the TLS settings live in the encrypted extra settings; the
    # stored `ssl` switch used to be read back and then dropped here.
    tls = {k: extra.pop(k) for k in _TLS_FIELDS if k in extra}
    return ConnectorConfig(
        source_type=SourceType(conn["type"]), name=conn["name"],
        host=conn.get("host") or "", port=conn.get("port"),
        username=conn.get("username") or "", password=password or "",
        database=database, credentials_json=credentials, extra_params=extra or None,
        ssl=bool(conn.get("ssl")), **tls,
    )


class ConnectionCreateRequest(BaseModel):
    name: str
    type: str  # postgresql, mysql, bigquery, sqlite, csv, duckdb
    host: Optional[str] = None
    port: Optional[int] = None
    database: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    ssl: bool = False
    extra: Dict[str, Any] = Field(default_factory=dict)


class ConnectorTableListResponse(BaseModel):
    connector_id: str
    tables: List[str]
    total_count: int


class ProfileTableRequest(BaseModel):
    connector_type: str
    connector_config: Dict[str, Any]
    table_name: str


# ── Connector discovery endpoints ────────────────────────────────────

@router.get("/connectors/available")
async def list_available_connectors(include_unavailable: bool = True):
    """List connectors via the central registry. Set
    ``?include_unavailable=false`` to hide types whose driver isn't installed."""
    specs = available_connectors(include_unavailable=include_unavailable)
    return {"connectors": [s.to_dict() for s in specs]}


@router.get("/connectors/registry")
async def connectors_registry(include_unavailable: bool = True):
    """Full registry payload — same shape as ``/connectors/available`` but
    explicit about being the registry endpoint, for clients that want to
    drive a generic catalog UI off it."""
    specs = available_connectors(include_unavailable=include_unavailable)
    return {
        "success": True,
        "count": len(specs),
        "connectors": [s.to_dict() for s in specs],
    }


def _build_connector_config(connector_type: str, label: str, config: Dict[str, Any]) -> ConnectorConfig:
    """Build a ConnectorConfig from a caller-supplied body.

    `source_type` and `name` come from the PATH and a server-side label, so
    they must be removed from the body before it is splatted — otherwise a
    client that echoes either field back (the natural thing to do, since both
    appear in the config objects this API returns) collides with the explicit
    keyword and the request dies with

        TypeError: ConnectorConfig() got multiple values for keyword
        argument 'source_type'

    reaching the caller as a bare 500 / "Internal server error", because
    sanitize_error correctly refuses to leak the traceback. All three connector
    endpoints had this, so testing a connection could never succeed from any
    client that round-tripped the config. Found by POSTing a realistic body at
    the live deployment.

    The path parameter wins on purpose: the URL is the authoritative statement
    of which connector this is, and honouring a conflicting body value would
    let a caller instantiate a different connector than the one they addressed.
    """
    body = {k: v for k, v in config.items() if k not in ("source_type", "name")}
    return ConnectorConfig(source_type=SourceType(connector_type), name=label, **body)


@router.post("/connectors/{connector_type}/test")
async def test_connector(connector_type: str, config: Dict[str, Any], http_request: Request):
    """Test connector configuration."""
    try:
        connector_config = _build_connector_config(
            connector_type, f"test-{connector_type}", config
        )
        connector = await _make_connector(connector_type, connector_config, http_request)
        if connector is None:
            raise ValueError(f"Unknown connector type: {connector_type}")

        connected = await connector.connect()
        if connected:
            tables = await connector.list_tables()
            await connector.disconnect()
            return {"success": True, "message": f"Connected successfully. Found {len(tables)} tables.", "table_count": len(tables)}
        return {"success": False, "message": "Failed to connect", "error": connector.connect_error}
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "message": "Test failed", "error": sanitize_error(e, logger=logger, context="connector test")}


@router.post("/connectors/{connector_type}/tables")
async def list_connector_tables(connector_type: str, config: Dict[str, Any], http_request: Request) -> ConnectorTableListResponse:
    """List tables from a connector."""
    try:
        connector_config = _build_connector_config(connector_type, f"list-{connector_type}", config)
        connector = await _make_connector(connector_type, connector_config, http_request)
        if connector is None:
            raise ValueError(f"Unknown connector type: {connector_type}")
        if not await connector.connect():
            raise HTTPException(status_code=502, detail=connector.connect_error)
        tables = await connector.list_tables()
        await connector.disconnect()
        return ConnectorTableListResponse(connector_id=f"test-{connector_type}", tables=tables, total_count=len(tables))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=sanitize_error(e, logger=logger, context=f"list tables {connector_type}"),
        )


@router.post("/connectors/{connector_type}/profile")
async def profile_table(connector_type: str, request: ProfileTableRequest, http_request: Request) -> Dict[str, Any]:
    """Profile a table from connector."""
    try:
        connector_config = _build_connector_config(connector_type, f"profile-{connector_type}", request.connector_config)
        connector = await _make_connector(connector_type, connector_config, http_request)
        if connector is None:
            raise ValueError(f"Unknown connector type: {connector_type}")
        if not await connector.connect():
            raise HTTPException(status_code=502, detail=connector.connect_error)
        try:
            await _table_reference(connector, request.table_name)
            return json_safe(await connector.profile_table(request.table_name))
        finally:
            await connector.disconnect()
    except (HTTPException, AuraError):
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=sanitize_error(e, logger=logger, context=f"profile table {connector_type}"),
        )


# ── Connection CRUD ──────────────────────────────────────────────────

@router.get("/connections")
async def get_connections(request: Request):
    """List all registered data source connections."""
    from pathlib import Path

    from api_gateway.routers.workspaces import tenant_upload_dir

    # Workspace-scoped. This listing previously returned EVERY organisation's
    # connections — host, port, database, username — because the store was a
    # single unfiltered dict.
    conns = await persistence.list_connections(current_workspace_id(request))
    file_sources = 0
    try:
        # Count datasets in the CALLER's per-tenant upload dir (matches
        # GET /files and the dashboard) — consistent + ignores the
        # internal cache dirs beside the workspace folders.
        _tracked = {".csv", ".json", ".parquet", ".xlsx", ".xls"}
        upload_dir = Path(tenant_upload_dir(request))
        if upload_dir.exists():
            file_sources = sum(
                1 for f in upload_dir.iterdir()
                if f.is_file() and f.suffix.lower() in _tracked
            )
    except Exception:
        pass
    return {"success": True, "connections": conns, "count": len(conns), "file_sources": file_sources}


@router.post("/connections")
async def create_connection(req: ConnectionCreateRequest, request: Request):
    """Register a new data source connection.

    The connector ``type`` is validated against the registry — unknown or
    driver-missing types are rejected at create-time rather than failing
    confusingly later when the user clicks Test."""
    spec = get_connector(req.type)
    if spec is None:
        valid = [s.id for s in available_connectors(include_unavailable=True)]
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": f"Unknown connector type '{req.type}'.",
                "valid_types": valid,
            },
        )
    if not spec.available:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": f"Connector '{req.type}' is registered but unavailable.",
                "reason": spec.unavailable_reason or "driver not installed",
            },
        )

    workspace_id = current_workspace_id(request)
    if any(conn["name"].lower() == req.name.lower() for conn in await persistence.list_connections(workspace_id)):
        # BUG-697: chat's copies of a table carry the connection's name, so one database's would replace the other's.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"There is already a connection called '{req.name}'. Choose another name.",
        )

    extra = _validated_extra(spec, req.extra)
    await _check_network_host(req.type, req.host)
    database = req.database
    if req.type in _SERVER_FILE_CONNECTORS:
        # BUG-232: refuse at save time too, and store the resolved in-uploads path.
        probe = ConnectorConfig(source_type=SourceType(req.type), name="probe", database=database)
        _confine_server_file_paths(req.type, probe, request)
        database = probe.database

    ts = datetime.now()
    now = ts.isoformat()
    record = {
        "id": str(_uuid.uuid4()),
        "workspace_id": workspace_id,
        "name": req.name, "type": req.type,
        "host": req.host, "port": req.port, "database": database,
        "username": req.username, "ssl": req.ssl,
        "created_at": now, "created_ts": ts.timestamp(), "updated_at": now,
    }
    # The password is passed SEPARATELY from `record` and encrypted inside the
    # repository, so a plaintext secret is never a member of the dict that gets
    # logged or returned. It used to be read off the request and then simply
    # dropped, which is why no saved connection could ever authenticate.
    conn = await persistence.insert_connection(record, req.password, extra)
    logger.info("Connection created: %s (%s/%s)", conn["id"], req.type, req.name)
    return {"success": True, "connection": conn}


@router.post("/connections/{connection_id}/test")
async def test_connection_by_id(connection_id: str, request: Request):
    """Test an existing connection by ID, using its REAL stored credential."""
    wsid = current_workspace_id(request)
    conn = await persistence.get_connection(connection_id, wsid)
    if not conn:
        # 404 for another workspace's id too — a 403 would confirm it exists.
        raise HTTPException(status_code=404, detail="Connection not found")
    try:
        # Decrypt only here, where a real connection is about to be opened.
        # This test previously always passed password="" and so could never
        # report anything truthful about whether the connection works.
        password = await persistence.get_connection_secret(connection_id, wsid)
        connector_config = _stored_connector_config(
            conn, password, await persistence.get_connection_extra(connection_id, wsid),
        )
        connector = await _make_connector(conn["type"], connector_config, request)
        if connector is None:
            return {"success": True, "message": f"Connection type '{conn['type']}' registered (test skipped)"}
        connected = await connector.connect()
        if connected:
            tables = await connector.list_tables()
            await connector.disconnect()
            await persistence.update_connection_status(
                connection_id, wsid, is_active=True,
                last_tested=datetime.now().isoformat(), table_count=len(tables),
            )
            return {"success": True, "message": f"Connected. Found {len(tables)} tables.", "table_count": len(tables)}
        # Record the failure too, so the UI can show a connection as broken
        # rather than leaving a stale "active" badge from an earlier success.
        await persistence.update_connection_status(
            connection_id, wsid, is_active=False,
            last_tested=datetime.now().isoformat(),
        )
        return {"success": False, "message": connector.connect_error}
    except HTTPException as e:  # refused before connecting, for example a certificate that cannot be read
        return {"success": False, "message": e.detail}
    except Exception as e:
        return {"success": False, "message": sanitize_error(e, logger=logger, context="connection test by id")}


@router.delete("/connections/{connection_id}")
async def delete_connection(connection_id: str, request: Request):
    """Remove a registered connection."""
    wsid = current_workspace_id(request)
    conn = await persistence.get_connection(connection_id, wsid)
    if not conn or not await persistence.delete_connection(connection_id, wsid):
        raise HTTPException(status_code=404, detail="Connection not found")
    return {"success": True, "message": f"Connection '{conn['name']}' deleted"}


@router.get("/connections/{connection_id}/schema")
async def get_connection_schema(connection_id: str, request: Request):
    """Get table/column schema for a connection."""
    wsid = current_workspace_id(request)
    conn = await persistence.get_connection(connection_id, wsid)
    if not conn:
        raise HTTPException(status_code=404, detail="Connection not found")
    try:
        # Same fix as the test endpoint: introspection needs the real
        # credential, and passing password="" meant this could only ever
        # succeed against a database that requires no authentication.
        password = await persistence.get_connection_secret(connection_id, wsid)
        connector_config = _stored_connector_config(
            conn, password, await persistence.get_connection_extra(connection_id, wsid),
        )
        connector = await _make_connector(conn["type"], connector_config, request)
        if connector is None:
            return {"success": True, "schema": {}, "tables": [], "message": "Schema introspection not available for this type"}
        if not await connector.connect():
            return {"success": False, "error": connector.connect_error, "schema": {}}
        tables = await connector.list_tables()
        schema: Dict[str, List[str]] = {}
        for t in tables[:50]:
            try:
                # BUG-366: this read profile_table()["columns"] as a dict of names, but
                # every connector returns a column COUNT there, so each table came back
                # with no columns -- after a full profile (sample + COUNT(*)) per table.
                # get_table_schema is the cheap call that actually lists them.
                described = await connector.get_table_schema(t)
                schema[t] = [c["name"] for c in described.get("columns", []) if isinstance(c, dict) and "name" in c]
            except Exception:
                schema[t] = []
        await connector.disconnect()
        return {"success": True, "schema": schema, "tables": tables, "table_count": len(tables)}
    except HTTPException as e:
        return {"success": False, "error": e.detail, "schema": {}}
    except Exception as e:
        return {"success": False, "error": sanitize_error(e, logger=logger, context="connection schema"), "schema": {}}


@router.get("/databases/test/{db_type}")
async def test_database_connection(db_type: str, request: Request):
    """Proxy to database service for connection testing.

    BUG-060: the caller's Authorization header was never forwarded (so a
    downstream service requiring auth always 401'd), and the upstream's
    status code was dropped in favor of always returning 200 — turning an
    upstream failure into a browser-visible success. Same class of bug as
    the UASR proxy in pipelines.py; fixed the same way (backend.md's proxy
    rule: forward Authorization, preserve status_code).
    """
    try:
        headers = {}
        auth = request.headers.get("Authorization")
        if auth:
            headers["Authorization"] = auth
        # BUG-431: the gateway is configured with AURA_CONNECTORS_URL; the name read
        # here was set nowhere, so this always probed the gateway's own localhost.
        db_svc = os.getenv("AURA_CONNECTORS_URL", "http://localhost:8002")
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(f"{db_svc}/databases/test/{db_type}", headers=headers)
        try:
            payload = response.json()
        except ValueError:
            payload = {"error": "UPSTREAM_NOT_JSON", "message": response.text[:500]}
        return JSONResponse(status_code=response.status_code, content=payload)
    except Exception as e:
        sanitize_error(e, logger=logger, context=f"database service proxy {db_type}")
        return JSONResponse(status_code=503, content={"error": "Database service unavailable", "status": "error"})
# ── Connection → Ingest bridge (end-to-end slice) ────────────────────
# Reads rows from an attached connection and streams them through the
# UASR self-healing ingest pipeline in batches, then records a dataset
# profile to the metadata store. This is the seam that proves the whole
# product path — connector → UASR drift/heal → metadata — with real data.

_UASR_URL = os.getenv("AURA_UASR_URL", "http://localhost:8009")


async def _table_reference(connector: Any, table_name: str) -> str:
    """BUG-693: the name used to be spliced in as typed, so it could not have a capital, a space or a dash, and
    ``user`` in PostgreSQL read the name of the login instead of the table."""
    try:
        return await connector.table_reference(table_name)
    except ValueError as e:  # a NUL byte, or a character BigQuery has no way to quote
        raise HTTPException(status_code=400, detail=str(e))


def _reports_errors(connector: Any) -> Dict[str, bool]:
    """BUG-505: without this argument the SQL connectors answer a failed query with no rows."""
    known = inspect.signature(connector.execute_query).parameters
    return {"raise_errors": True} if "raise_errors" in known else {}


async def _post_rows(client: httpx.AsyncClient, path: str, body: Dict[str, Any]) -> httpx.Response:
    """BUG-691: httpx's own ``json=`` can write neither amounts nor dates. An amount goes as a number, so that UASR
    can check it for a unit fault."""
    content = await asyncio.to_thread(lambda: json.dumps(json_safe(body), default=float))
    return await client.post(f"{_UASR_URL}{path}", content=content, headers={"Content-Type": "application/json"})


class ConnectorIngestRequest(BaseModel):
    """Pull rows from a connector table and stream them through UASR."""
    connector_config: Dict[str, Any] = Field(default_factory=dict)
    table_name: str
    source_id: Optional[str] = None
    batch_size: int = 500
    max_rows: Optional[int] = None
    # BUG-563: True re-registers the baseline from this run's first chunk. It used to
    # default to True, so every run made its own data the new normal and drift since
    # the last run was never reported. By default a baseline is seeded only for a
    # source that has none.
    register_baseline: bool = False


_SEVERITY_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}


def _record_drift(drift_by_type: Dict[Any, Dict[str, Any]], result: Dict[str, Any]) -> None:
    """Fold one drifted batch into the run's per-drift-type summary.

    BUG-561 review: after one upstream rename every batch of the run drifts, so one
    event per batch sent ~200 webhooks for a single rename of a 100k-row table. The
    run's drift is summarised per drift_type (count, worst severity, first event id)
    and announced once at the end.
    """
    entry = drift_by_type.setdefault(result.get("drift_type"), {
        "drifted_batches": 0, "severity": None, "drift_event_id": result.get("drift_event_id"),
    })
    entry["drifted_batches"] += 1
    sev = result.get("severity")
    if sev is not None and _SEVERITY_RANK.get(sev, -1) >= _SEVERITY_RANK.get(entry["severity"], -1):
        entry["severity"] = sev
    if entry["drift_event_id"] is None:
        entry["drift_event_id"] = result.get("drift_event_id")


async def _publish_drift(
    source_id: str, workspace_id: str, connector_type: str, table: str,
    drift_type: Any, summary: Dict[str, Any],
) -> None:
    """Announce one drift type seen in an ingest run on the event bus.

    BUG-561: the webhook dispatcher turns a uasr 'data' event whose payload has
    drift_detected into uasr.drift, but nothing published one -- the bridge only
    counted drift, so a webhook subscribed to uasr.drift never fired. The event
    carries the caller's workspace so only that workspace's subscriptions get it.
    One event per (source_id, drift_type) per run, with the drifted-batch count.
    """
    from shared.streaming_manager import StreamEvent, streaming_manager

    await streaming_manager.publish(StreamEvent(
        topic="uasr:drift",
        event_type="data",
        payload={
            "drift_detected": True,
            "source_id": source_id,
            "drift_type": drift_type,
            "severity": summary["severity"],
            "drift_event_id": summary["drift_event_id"],
            "drifted_batches": summary["drifted_batches"],
            "connector_type": connector_type,
            "table": table,
        },
        workspace_id=workspace_id,
    ))


async def _paged_batches(connector: Any, query: str, batch_size: int, row_cap: int):
    """Page ``query`` with LIMIT/OFFSET for connectors that cannot stream one statement.

    BUG-469: without an ORDER BY these pages are not guaranteed a stable row order;
    the fallback keeps memory bounded to one batch rather than reading the table at once.
    """
    # BUG-505: a page that failed (a MySQL lock timeout on page 40) used to look like the end of the table.
    reports_errors = _reports_errors(connector)
    offset = 0
    while offset < row_cap:
        limit = min(batch_size, row_cap - offset)
        page = f"{query} LIMIT {limit} OFFSET {offset}"
        try:
            rows = await connector.execute_query(page, limit=limit, **reports_errors)
        except Exception as e:
            raise HTTPException(
                status_code=502,
                detail=f"Reading the source failed at row offset {offset}; {offset} rows were "
                       f"ingested before it failed: {sanitize_error(e, logger=logger, context='ingest page')}",
            )
        if not rows:
            return
        yield rows
        offset += len(rows)
        if len(rows) < limit:
            return


@router.post("/connectors/{connector_type}/ingest")
async def ingest_connector_data(connector_type: str, req: ConnectorIngestRequest, request: Request):
    """Stream a connector table through the UASR self-healing pipeline.

    Flow: build connector → connect → (optionally) register the first
    batch as the drift baseline → page the table in ``batch_size`` chunks,
    POSTing each chunk to ``/uasr/ingest`` → persist a dataset profile to
    the metadata store → return a per-batch summary (rows, drift, latency).
    """
    import httpx

    if req.batch_size < 1 or req.batch_size > 50000:
        raise HTTPException(status_code=400, detail="batch_size must be in [1, 50000]")

    try:
        connector_config = ConnectorConfig(
            source_type=SourceType(connector_type),
            name=f"ingest-{connector_type}",
            **req.connector_config,
        )
    except (ValueError, TypeError) as e:
        raise HTTPException(status_code=400, detail=sanitize_error(e, logger=logger, context="ingest config"))

    connector = await _make_connector(connector_type, connector_config, request)
    if connector is None:
        raise HTTPException(status_code=400, detail=f"Connector type '{connector_type}' does not support ingest")

    connected = await connector.connect()
    if not connected:
        raise HTTPException(status_code=502, detail=f"Could not connect to {connector_type} source. {connector.connect_error}")

    # BUG-193: bound how much one request may pull through the single worker.
    if req.max_rows is not None and req.max_rows > _SYNC_ROW_CEILING:
        await connector.disconnect()
        raise HTTPException(
            status_code=400,
            detail=f"max_rows may not exceed {_SYNC_ROW_CEILING:,}",
        )
    row_cap = req.max_rows if req.max_rows is not None else _SYNC_ROW_CEILING
    truncated = False

    # BUG-195: the UASR baseline/drift state and the dataset profile are keyed by
    # source_id, which was global -- two workspaces ingesting the same source name shared
    # (and overwrote) each other's state. Namespace it by the caller's workspace/tenant.
    wsid = current_workspace_id(request)
    source_id = f"{wsid}::{req.source_id or f'{connector_type}:{req.table_name}'}"
    batches: List[Dict[str, Any]] = []
    batch_count = 0
    total_rows = 0
    drift_events = 0
    drift_by_type: Dict[Any, Dict[str, Any]] = {}

    try:
        query = f"SELECT * FROM {await _table_reference(connector, req.table_name)}"
        schema = await connector.get_table_schema(req.table_name)
        schema_snapshot = {
            c["name"]: c.get("type") for c in schema.get("columns", [])
        } if isinstance(schema, dict) else None

        offset = 0
        first = True
        # BUG-229: forward the caller's credentials -- UASR rejects unauthenticated
        # calls when JWT is on, and every batch then "succeeded" with an error body.
        uasr_headers = {}
        if request.headers.get("Authorization"):
            uasr_headers["Authorization"] = request.headers["Authorization"]
        # BUG-469: separate LIMIT/OFFSET statements with no ORDER BY may each see a
        # different row order, so the batches overlapped and skipped rows. A connector
        # that can stream one statement (Postgres: server-side cursor in one REPEATABLE
        # READ transaction) is read that way. Reading the whole table in one
        # execute_query call instead would hold up to row_cap rows in the single worker,
        # so a connector without streaming keeps the paged read, one batch at a time.
        stream = getattr(connector, "stream_query", None)
        batch_iter = (
            stream(query, req.batch_size, row_cap) if stream is not None
            else _paged_batches(connector, query, req.batch_size, row_cap)
        )
        # aclosing: a mid-stream failure must release the cursor's pooled connection
        # before the finally's disconnect() closes the pool, which waits for it -- so
        # the UASR error paths below raise without disconnecting inside this block.
        async with (
            contextlib.aclosing(batch_iter) as batch_stream,
            httpx.AsyncClient(timeout=120, headers=uasr_headers) as client,
        ):
            async for rows in batch_stream:
                if not rows:
                    break

                columns = list(rows[0].keys())

                if first:
                    try:
                        base_resp = await _post_rows(client, "/uasr/baseline", {
                            "source_id": source_id,
                            "columns": columns,
                            "rows": rows,
                            "schema_snapshot": schema_snapshot,
                            # BUG-563: UASR keeps an existing baseline unless the
                            # caller explicitly asked to replace it.
                            "only_if_absent": not req.register_baseline,
                        })
                        if base_resp.status_code >= 400:
                            logger.warning("UASR baseline registration returned HTTP %s", base_resp.status_code)
                    except httpx.HTTPError as e:
                        logger.warning("UASR baseline registration failed: %s", e)
                    first = False

                try:
                    resp = await _post_rows(client, "/uasr/ingest", {
                        "source_id": source_id,
                        "columns": columns,
                        "rows": rows,
                        "schema_snapshot": schema_snapshot,
                        "metadata": {"connector_type": connector_type, "table": req.table_name},
                    })
                except httpx.HTTPError as e:
                    raise HTTPException(status_code=502, detail=f"UASR ingest failed: {sanitize_error(e, logger=logger, context='uasr ingest')}")
                # BUG-229: a 4xx/5xx from UASR used to be parsed as a result and the
                # batch counted as ingested; stop and report the real upstream status.
                if resp.status_code >= 400:
                    raise HTTPException(
                        status_code=502,
                        detail=f"UASR ingest returned HTTP {resp.status_code} at row offset {offset}; "
                               f"{total_rows} rows were ingested before it failed",
                    )
                try:
                    result = resp.json()
                except ValueError:
                    raise HTTPException(status_code=502, detail="UASR ingest returned a non-JSON response")

                drifted = bool(result.get("drift_detected") or (result.get("drift") or {}).get("detected"))
                if drifted:
                    drift_events += 1
                    _record_drift(drift_by_type, result)
                total_rows += len(rows)
                batch_count += 1
                if len(batches) < _INGEST_DETAIL_LIMIT:
                    batches.append({
                        "offset": offset,
                        "rows": len(rows),
                        "drift_detected": drifted,
                        "result": result,
                    })

                offset += len(rows)
        truncated = req.max_rows is None and total_rows >= row_cap
    finally:
        await connector.disconnect()
        # BUG-561 review: announced once per drift type per run, and also when a later
        # batch failed -- the drift already detected is real and must not be dropped.
        for drift_type, summary in drift_by_type.items():
            try:
                await _publish_drift(source_id, wsid, connector_type, req.table_name, drift_type, summary)
            except Exception as e:
                logger.warning("drift event publish failed: %s", sanitize_error(e, logger=logger, context="drift publish"))

    # Persist a dataset profile to the metadata store (best-effort).
    profile_recorded = False
    try:
        from metadata_store.repository import get_repository
        async for repo in get_repository():
            await repo.upsert_dataset_profile(
                file_id=source_id,
                dataset_name=f"{connector_type}:{req.table_name}",
                profile={
                    "source": connector_type,
                    "table": req.table_name,
                    "schema": schema_snapshot,
                    "batches": batch_count,
                    "drift_events": drift_events,
                },
                rows_count=total_rows,
                columns_count=len(schema_snapshot) if schema_snapshot else None,
                workspace_id=wsid,
            )
            profile_recorded = True
            break
    except ImportError:
        logger.info("metadata_store repository unavailable; skipping profile record")
    except Exception as e:
        logger.warning("dataset profile record failed: %s", sanitize_error(e, logger=logger, context="ingest profile"))

    return {
        "success": True,
        "source_id": source_id,
        "table": req.table_name,
        "total_rows": total_rows,
        "batches": batch_count,
        "truncated": truncated,
        "drift_events": drift_events,
        "profile_recorded": profile_recorded,
        "detail": batches,
    }


# ── Connection -> Chat bridge ("sync to chat") ────────────────────────
# Chat's SQL generation and DPC dual-paradigm pandas cross-check are both
# built around DuckDB (shared.duckdb_factory.new_connection(), run_orchestrator
# with duckdb_con=con), so making them dialect-aware per connector type would
# be a large, risky rewrite of the orchestrator, SQL-gen agent, and DPC
# verifier. Instead: materialize a connector table as a parquet file in the
# tenant's upload directory. shared/data_utils.py::build_schema_context_cached
# already scans that directory for .csv/.parquet/.json files, so chat picks
# up a synced table on the NEXT request with zero changes to chat.py, the
# LangGraph orchestrator, or the DPC verifier.

_FILENAME_UNSAFE_RE = re.compile(r"[^\w.\- ]")


def _safe_filename_component(s: str) -> str:
    """Part of the snapshot's name, "<connection>__<table>.parquet". BUG-697: "Shop 1" and "Shop_1", and all names
    without a Latin letter, used to become one name, and the last table copied replaced the others."""
    slug = _FILENAME_UNSAFE_RE.sub("_", s).strip(". ").encode()[:80].decode(errors="ignore")  # a name has 255 bytes
    return slug if slug == s else f"{slug}_{hashlib.sha256(s.encode()).hexdigest()[:8]}"


# Above this row count, an unbounded sync is refused unless the caller sets
# max_rows explicitly. This is a best-effort guard: it relies on
# connector.profile_table()'s COUNT(*), which not every connector implements
# cheaply (or at all) — when it's unavailable we fall through and rely on
# batch_size/max_rows pagination alone as the hard memory bound.
_SYNC_ROW_CEILING = 2_000_000
# Per-batch UASR results returned by /ingest; the batch count is always exact.
_INGEST_DETAIL_LIMIT = 50


class ConnectionSyncRequest(BaseModel):
    """Pull a connector table's rows and materialize them into the tenant's
    upload directory as a parquet snapshot, so chat can query it."""
    table_name: str
    max_rows: Optional[int] = None
    batch_size: int = 5000


@router.post("/connections/{connection_id}/sync")
async def sync_connection_table(connection_id: str, req: ConnectionSyncRequest, request: Request) -> Dict[str, Any]:
    """Materialize ``table_name`` from a registered connection into the
    caller's upload directory as ``<connection_name>__<table_name>.parquet``.

    Re-syncing the same connection+table OVERWRITES the previous snapshot
    (the filename is deterministic), so this is safe to call repeatedly —
    it does not accumulate duplicate files.
    """
    if req.batch_size < 1 or req.batch_size > 50000:
        raise HTTPException(status_code=400, detail="batch_size must be in [1, 50000]")
    if req.max_rows is not None and req.max_rows < 1:
        raise HTTPException(status_code=400, detail="max_rows must be positive")
    if req.max_rows is not None and req.max_rows > _SYNC_ROW_CEILING:
        raise HTTPException(
            status_code=400, detail=f"max_rows may not exceed {_SYNC_ROW_CEILING:,}"
        )

    wsid = current_workspace_id(request)
    conn = await persistence.get_connection(connection_id, wsid)
    if not conn:
        # 404 for another workspace's id too — same reasoning as
        # test_connection_by_id: a 403 would confirm the id exists.
        raise HTTPException(status_code=404, detail="Connection not found")

    # Decrypt only here, where a real connection is about to be opened.
    password = await persistence.get_connection_secret(connection_id, wsid)
    connector_config = _stored_connector_config(
        conn, password, await persistence.get_connection_extra(connection_id, wsid),
    )
    connector = await _make_connector(conn["type"], connector_config, request)
    if connector is None:
        raise HTTPException(status_code=400, detail=f"Connector type '{conn['type']}' does not support sync")

    try:
        connected = await connector.connect()
        if not connected:
            raise HTTPException(status_code=502, detail=f"Could not connect to {conn['type']} source. {connector.connect_error}")

        row_estimate = None
        try:
            reference = await _table_reference(connector, req.table_name)
            if req.max_rows is None:
                try:
                    profile = await connector.profile_table(req.table_name)
                    row_estimate = profile.get("rows") if isinstance(profile, dict) else None
                except Exception:
                    row_estimate = None
                if isinstance(row_estimate, int) and row_estimate > _SYNC_ROW_CEILING:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Table '{req.table_name}' has ~{row_estimate:,} rows, above "
                            f"the {_SYNC_ROW_CEILING:,}-row safety ceiling. Pass max_rows "
                            "to sync a bounded slice."
                        ),
                    )

            # BUG-193: with no max_rows and no usable row estimate the read used to be
            # unbounded; read at most one row past the ceiling so an over-large table is
            # detected and refused instead of exhausting the worker's memory.
            fetch_cap = req.max_rows if req.max_rows is not None else _SYNC_ROW_CEILING + 1
            # BUG-469: one statement, not LIMIT/OFFSET pages. Without an ORDER BY (and no
            # column is known to be orderable or unique) the source may return a different
            # row order for each page, so pages overlapped and skipped rows while the total
            # still matched COUNT(*). A single statement reads one consistent scan; every
            # row is held in memory for the snapshot anyway, so paging saved nothing.
            reports_errors = _reports_errors(connector)
            try:
                all_rows: List[Dict[str, Any]] = await connector.execute_query(
                    f"SELECT * FROM {reference}", limit=fetch_cap, **reports_errors,
                )
            except Exception as e:
                reason = sanitize_error(e, logger=logger, context="connection sync", fallback="The query failed.")
                raise HTTPException(
                    status_code=502,
                    detail=f"'{req.table_name}' could not be read; an earlier copy is left unchanged. {reason}",
                )
            if all_rows:
                columns = list(all_rows[0])
            else:  # an empty table is copied too, and a Parquet file without columns cannot be read
                described = await connector.get_table_schema(req.table_name)
                columns = [c["name"] for c in described.get("columns", [])]
        finally:
            await connector.disconnect()

        if req.max_rows is None and len(all_rows) > _SYNC_ROW_CEILING:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Table '{req.table_name}' has more than {_SYNC_ROW_CEILING:,} rows, above "
                    "the safety ceiling. Pass max_rows to sync a bounded slice."
                ),
            )

        # BUG-190: the connectors swallow query errors and hand back [] (or stop paging
        # early), so a failure looked identical to "no rows" and this overwrote the previous
        # good snapshot with an empty or truncated one. Refuse to write unless the result is
        # confirmed complete; the existing snapshot is left untouched.
        if not all_rows and row_estimate != 0 and not reports_errors:
            raise HTTPException(
                status_code=502,
                detail=(
                    f"The source returned no rows for '{req.table_name}' and did not confirm the table "
                    "is empty (the query may have failed). The existing snapshot was left unchanged."
                ),
            )
        if req.max_rows is None and isinstance(row_estimate, int) and len(all_rows) < row_estimate:
            raise HTTPException(
                status_code=502,
                detail=(
                    f"Only {len(all_rows):,} of ~{row_estimate:,} rows could be read from '{req.table_name}'. "
                    "The existing snapshot was left unchanged; retry, or pass max_rows for a bounded slice."
                ),
            )

        import pyarrow as pa
        import pyarrow.parquet as pq

        def _column(name: str) -> pa.Array:
            values = [row[name] for row in all_rows]
            column = arrow_column(values, nan_is_null=True)
            # Parquet has no duration: DuckDB would read a number of microseconds.
            return text_column(values) if pa.types.is_duration(column.type) else column

        def _to_parquet_bytes() -> bytes:
            buf = io.BytesIO()
            # BUG-692: through pandas, whole numbers next to one NULL became rounded floats and a UUID failed the copy.
            pq.write_table(pa.table({name: _column(name) for name in columns}), buf)
            return buf.getvalue()

        parquet_bytes = await asyncio.to_thread(_to_parquet_bytes)

        file_name = f"{_safe_filename_component(conn['name'])}__{_safe_filename_component(req.table_name)}.parquet"

        from shared.storage import get_storage_backend

        tenant = _request_tenant(request)
        backend = get_storage_backend()
        # BUG-476: the snapshot lands in the same per-tenant store POST /upload caps, so
        # it gets the same check (files.py); otherwise syncing many tables filled the
        # shared volume past the quota. A re-sync replaces its own snapshot, so that
        # file does not count.
        from shared.upload_retention import over_quota, tenant_dir_bytes, tenant_quota_bytes
        tenant_dir = backend.tenant_dir(tenant) if hasattr(backend, "tenant_dir") else None
        used = await asyncio.to_thread(tenant_dir_bytes, tenant_dir, file_name)
        if used is None:
            existing = await asyncio.to_thread(backend.list, tenant)
            used = sum(o.size for o in existing if o.name != file_name)
        if over_quota([used], len(parquet_bytes)):
            raise HTTPException(
                status_code=413,
                detail=f"This snapshot would take your files past the {tenant_quota_bytes() // (1024 * 1024)}MB "
                       "storage limit; delete files you no longer need and try again.",
            )
        # BUG-239: the snapshot can be 2M rows; write() is a blocking file write / S3 put.
        await asyncio.to_thread(backend.write, tenant, file_name, parquet_bytes)

        # Same post-write step POST /upload takes (files.py) — the DuckDB
        # schema-context cache is keyed on a fingerprint of the upload dir's
        # contents, so a stale cache entry would otherwise hide the new
        # table from chat until that fingerprint's TTL/next natural miss.
        from shared.data_utils import invalidate_schema_cache
        await invalidate_schema_cache()

        row_count = len(all_rows)
        synced_at = datetime.now().isoformat()
        logger.info(
            "Synced connection %s table %s -> %s (%d rows)",
            connection_id, req.table_name, file_name, row_count,
        )
        return {
            "success": True,
            "connection_id": connection_id,
            "table_name": req.table_name,
            "file_name": file_name,
            "row_count": row_count,
            "synced_at": synced_at,
        }
    except (HTTPException, AuraError):
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=sanitize_error(e, logger=logger, context="connection sync"),
        )
