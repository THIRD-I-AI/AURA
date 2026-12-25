"""
API Gateway persistence layer — Sprint P-1.

Replaces three in-memory dictionaries in ``routers/queries.py`` with a
real Postgres-backed (SQLite-in-dev) SQLAlchemy persistence layer:

  * ``_query_history_store``  → ``gateway_query_history`` table
  * ``_saved_queries_store``  → ``gateway_saved_queries`` table
  * ``_share_tokens_store``   → ``gateway_share_tokens`` table

Why this matters
----------------
Pre-Sprint-P-1, the gateway could not run with ``replicas > 1``: each
pod had its own isolated history + saved-queries + share tokens. With
this module, all three stores live in a shared database — horizontal
scaling becomes safe. Also fixes the O(n) share-token revoke and the
linear scans through saved-queries lists.

Schema design
-------------
Per the inventory from the survey phase:

* **query_history**: append-only, capped at 200 globally (no workspace
  scoping). Newest-first reads via an index on ``timestamp``.
* **saved_queries**: per-workspace, capped at 500 per workspace.
  Composite index on ``(workspace_id, created_ts DESC)`` for the
  ordered list endpoint. ``starred`` toggle drives a secondary sort.
* **share_tokens**: opaque URL-safe token → saved_query_id mapping.
  Indexed on ``saved_query_id`` so the bulk-revoke-on-delete path is
  O(log n) instead of the O(n) dict scan it was before.

This module is self-contained: it owns its engine, models, and
session factory. It does NOT depend on ``metadata_store/`` (which is
a separate microservice running in a different process). Sharing the
DB URL across services is a deployment concern, not a code one.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Dict, List, Optional

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    delete,
    func,
    select,
    update,
)
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

logger = logging.getLogger("aura.api_gateway.persistence")


# ── ORM Base + models ─────────────────────────────────────────────────


class Base(DeclarativeBase):
    """Single DeclarativeBase shared by all gateway tables.

    Kept separate from metadata_store's Base so the two services'
    schemas evolve independently and a Postgres deployment can host
    them in distinct databases or schemas if operators want isolation.
    """


class QueryHistoryRow(Base):
    """One row per executed query — append-only, capped at 200.

    ``timestamp`` is the wire-format ISO string (matches the historic
    dict shape so endpoint responses are byte-identical to the
    in-memory version). ``created_ts`` is a numeric column we index
    on for cheap newest-first ORDER BY.
    """

    __tablename__ = "gateway_query_history"

    id = Column(String(64), primary_key=True)
    workspace_id = Column(String(64), nullable=True, index=True)
    prompt = Column(Text, nullable=False, default="")
    sql = Column(Text, nullable=False, default="")
    status = Column(String(32), nullable=False, default="success")
    rows = Column(Integer, nullable=False, default=0)
    execution_time = Column(Float, nullable=False, default=0.0)
    timestamp = Column(String(64), nullable=False)
    created_ts = Column(Float, nullable=False, index=True)

    __table_args__ = (
        Index("ix_query_history_created_ts_desc", created_ts.desc()),
    )


class SavedQueryRow(Base):
    """One row per saved query, workspace-scoped, capped at 500/ws.

    The ``schedule`` field is canonical-JSON text — Pydantic on the
    way out parses back into a dict. Storing as TEXT (not JSONB)
    keeps the schema portable across SQLite + Postgres without
    dialect-specific column types; the schedule field is small so
    the indexing benefit of JSONB doesn't matter here.
    """

    __tablename__ = "gateway_saved_queries"

    id = Column(String(64), primary_key=True)
    workspace_id = Column(String(64), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    sql = Column(Text, nullable=False)
    prompt = Column(Text, nullable=True)
    starred = Column(Boolean, nullable=False, default=False)
    created_at = Column(String(64), nullable=False)
    created_ts = Column(Float, nullable=False)
    updated_at = Column(String(64), nullable=False)
    schedule_json = Column(Text, nullable=True)
    next_run_at = Column(String(64), nullable=True)
    last_run_at = Column(String(64), nullable=True)
    # ADR-002 phase 2a freshness. All three are UTC ISO strings. last_run_at cannot serve:
    # it moves on failed runs too. schedule_set_at restarts the clock whenever the
    # schedule is (re)set, so re-enabling a long-paused query is not instantly "late".
    # late_slot_at is the last missed slot already alerted and re-run; persisting it is
    # what keeps that re-run to once per slot across restarts and workers.
    last_success_at = Column(String(64), nullable=True)
    schedule_set_at = Column(String(64), nullable=True)
    late_slot_at = Column(String(64), nullable=True)

    __table_args__ = (
        # Composite index drives the ORDER BY starred DESC, created_ts DESC
        # used by the list endpoint. Postgres + SQLite both honour
        # multi-column indexes the same way.
        Index(
            "ix_saved_queries_ws_starred_created",
            workspace_id, starred.desc(), created_ts.desc(),
        ),
    )


class DashboardRow(Base):
    """One row per dashboard, workspace-scoped.

    Dashboards previously lived in a module-level Python list, so every
    dashboard a user built vanished on the next gateway restart — silently,
    and inconsistently with the saved-query library they are assembled from.

    ``tiles_json`` is canonical-JSON text rather than JSONB for the same
    reason ``SavedQueryRow.schedule_json`` is: it keeps the schema portable
    across SQLite and Postgres, and a tile list is far too small for JSONB
    indexing to matter.
    """

    __tablename__ = "gateway_dashboards"

    id = Column(String(64), primary_key=True)
    workspace_id = Column(String(64), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    tiles_json = Column(Text, nullable=False, default="[]")
    created_at = Column(String(64), nullable=False)
    created_ts = Column(Float, nullable=False)
    updated_at = Column(String(64), nullable=False)

    __table_args__ = (
        # Drives the list endpoint's newest-first ordering within a workspace.
        Index("ix_dashboards_ws_created", workspace_id, created_ts.desc()),
    )


class ConnectionRow(Base):
    """One row per external data-source connection, workspace-scoped.

    Connections previously lived in a module-level dict that was never
    filtered by tenant, so GET /connections returned EVERY organisation's
    connections — host, port, database and username — to any caller. On a
    multi-tenant platform that is a live disclosure, independent of the
    separate fact that the feature could not execute queries at all.

    ``password_encrypted`` holds a Fernet token from shared/credentials.py,
    never plaintext. It is excluded from the wire dict; callers that need to
    open a connection decrypt explicitly, so a stray response or log line
    cannot carry the secret.
    """

    __tablename__ = "gateway_connections"

    id = Column(String(64), primary_key=True)
    workspace_id = Column(String(64), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    type = Column(String(64), nullable=False)
    host = Column(String(255), nullable=True)
    port = Column(Integer, nullable=True)
    database = Column(String(255), nullable=True)
    username = Column(String(255), nullable=True)
    password_encrypted = Column(Text, nullable=True)
    # Fernet token over a JSON object of connector-specific settings (BigQuery's
    # credentials_json, FAISS's dimension, ...). Same handling as the password.
    config_encrypted = Column(Text, nullable=True)
    ssl = Column(Boolean, nullable=False, default=False)
    is_active = Column(Boolean, nullable=False, default=False)
    last_tested = Column(String(64), nullable=True)
    table_count = Column(Integer, nullable=False, default=0)
    created_at = Column(String(64), nullable=False)
    created_ts = Column(Float, nullable=False)
    updated_at = Column(String(64), nullable=False)

    __table_args__ = (
        Index("ix_connections_ws_created", workspace_id, created_ts.desc()),
    )


class SchemaContextRow(Base):
    """DB-persisted schema context — Sprint P-2b.

    Replaces the in-process-only ``schema_cache`` entry in
    ``shared/data_utils.py`` with a durable SQLite/Postgres row so the
    context survives process restarts. The expensive work (LLM header
    inference + O(N²) relationship probes) is done once in a background
    task after upload; subsequent query executions read the cached
    ``context_json`` without touching the LLM.

    Fingerprint: SHA-256 of ``(sorted upload-dir filenames + mtimes)``
    so a content-identical directory always hits the same row.
    Primary key is the fingerprint — upsert semantics fall out for free.
    """

    __tablename__ = "gateway_schema_context"

    fingerprint = Column(String(64), primary_key=True)
    context_json = Column(Text, nullable=False)
    last_indexed_at = Column(String(64), nullable=False)

    __table_args__ = (
        Index("ix_schema_context_indexed_at", "last_indexed_at"),
    )


class FileMetadataRow(Base):
    """Cached row count + size + last-modified for one uploaded file.

    Sprint P-2a: replaces the per-request DuckDB scan in the
    dashboard-stats endpoint. The endpoint used to open an
    in-memory DuckDB connection per file and run COUNT(*) every time
    a dashboard loaded — a full table scan per file per request,
    O(files × rows) per dashboard view. With this cache, the
    endpoint becomes a single SELECT (O(files)) and rows survive
    process restarts.

    Cache invalidation:
      * On upload: file path is re-indexed in a background task.
      * On a 60s tick: any file whose ``mtime`` differs from the
        cached value is re-indexed; deleted files have their row
        pruned.

    Primary key is the absolute ``file_path`` so the same path
    upserts cleanly without ID generation.
    """

    __tablename__ = "gateway_file_metadata"

    file_path = Column(String(512), primary_key=True)
    file_name = Column(String(255), nullable=False)
    file_suffix = Column(String(16), nullable=False)
    row_count = Column(Integer, nullable=False, default=0)
    size_bytes = Column(Integer, nullable=False, default=0)
    mtime = Column(Float, nullable=False, index=True)
    last_indexed_at = Column(String(64), nullable=False)


class ShareTokenRow(Base):
    """One row per active share token.

    The token is the primary key — it's already URL-safe + unique
    (24 bytes from ``secrets.token_urlsafe``). The saved_query_id
    has a separate index so the cascade-revoke path on
    ``DELETE /saved-queries/{id}`` hits an index instead of doing
    a sequential scan.
    """

    __tablename__ = "gateway_share_tokens"

    token = Column(String(64), primary_key=True)
    saved_query_id = Column(
        String(64),
        ForeignKey("gateway_saved_queries.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )


class LineageEdgeRow(Base):
    """Materialised table→query edge for the lineage graph — Sprint P-2c.

    One row per (table_name, saved_query_id) pair. Populated once at
    create_saved_query time by parsing the SQL with sqlglot; pruned
    automatically when the saved query is deleted via FK CASCADE.

    SQL is immutable after creation (the PATCH endpoint only allows
    name/starred edits), so this cache never needs a refresh tick —
    the write-time parse is the single source of truth.

    workspace_id is denormalised here so the list endpoint can filter
    in one SELECT without a join back to gateway_saved_queries.
    """

    __tablename__ = "gateway_lineage_edges"

    table_name = Column(String(255), primary_key=True)
    saved_query_id = Column(
        String(64),
        ForeignKey("gateway_saved_queries.id", ondelete="CASCADE"),
        primary_key=True,
    )
    workspace_id = Column(String(64), nullable=False, index=True)
    updated_at = Column(Float, nullable=False)


class ChatMessageRow(Base):
    """One chat message — tenant-scoped (S50), capped per (workspace, session).

    Replaces the in-memory ``_chat_history_store`` dict in routers/chat.py:
    durable across restarts, isolated per tenant (closing the cross-tenant
    read hole), and shared across replicas. ``timestamp`` is the wire ISO
    string; ``created_ts`` is numeric for ORDER BY.
    """

    __tablename__ = "gateway_chat_messages"

    id = Column(String(64), primary_key=True)
    workspace_id = Column(String(64), nullable=False, index=True)
    session_id = Column(String(128), nullable=False)
    type = Column(String(32), nullable=False, default="user")
    content = Column(Text, nullable=False, default="")
    metadata_json = Column(Text, nullable=True)
    timestamp = Column(String(64), nullable=False)
    created_ts = Column(Float, nullable=False)

    __table_args__ = (
        Index("ix_chat_ws_session_created", workspace_id, session_id, created_ts),
    )


class SyntheticJobRow(Base):
    """One synthetic-data generation job -- tenant-scoped (BUG-430).

    Replaces the router's in-memory dict: with more than one gateway worker a
    poll landed on a worker that had never seen the job and answered 404, and
    every restart lost every job. ``record_json`` is the job record the API
    returns; ``updated_ts`` moves on every status or progress write.
    """

    __tablename__ = "gateway_synthetic_jobs"

    job_id = Column(String(32), primary_key=True)
    workspace_id = Column(String(64), nullable=False, index=True)
    status = Column(String(16), nullable=False, default="queued")
    record_json = Column(Text, nullable=False)
    created_ts = Column(Float, nullable=False)
    updated_ts = Column(Float, nullable=False)


class WorkspaceRow(Base):
    """One workspace folder record (BUG-494).

    Replaces the workspaces router's in-memory list: under several gateway
    workers a workspace existed only on the worker that created it, and every
    restart deleted all of them. ``tenant_id`` is NULL for records created by
    unauthenticated (open-mode) callers. The shared ``default`` workspace is not
    stored; the router supplies it.
    """

    __tablename__ = "gateway_workspaces"

    id = Column(String(64), primary_key=True)
    tenant_id = Column(String(255), nullable=True, index=True)
    name = Column(Text, nullable=False)
    description = Column(Text, nullable=True)
    created_at = Column(String(64), nullable=False)
    updated_at = Column(String(64), nullable=False)


class PipelineRow(Base):
    """One saved pipeline — tenant-scoped (S50).

    Replaces the in-memory ``PipelineEngine._pipelines`` dict.
    ``definition_json`` is the full ``Pipeline.model_dump()``; the
    denormalised columns drive the list view without parsing JSON per row.
    """

    __tablename__ = "gateway_pipelines"

    id = Column(String(64), primary_key=True)
    workspace_id = Column(String(64), nullable=False, index=True)
    name = Column(String(255), nullable=False, default="")
    description = Column(Text, nullable=True)
    definition_json = Column(Text, nullable=False)
    status = Column(String(32), nullable=False, default="draft")
    source_label = Column(String(255), nullable=False, default="")
    sink_type = Column(String(64), nullable=False, default="")
    step_count = Column(Integer, nullable=False, default=0)
    tags_json = Column(Text, nullable=True)
    created_at = Column(String(64), nullable=False)
    updated_at = Column(String(64), nullable=False)
    created_ts = Column(Float, nullable=False)

    __table_args__ = (
        Index("ix_pipelines_ws_created", workspace_id, created_ts.desc()),
    )


# ── Engine + session factory ─────────────────────────────────────────


_engine: Optional[AsyncEngine] = None
_session_factory: Optional[async_sessionmaker[AsyncSession]] = None
# Tracks whether the schema has been created in the current engine.
# Reset when the engine itself is recreated (e.g. in tests via
# ``reset_all_for_tests`` or a fixture that swaps GATEWAY_DATABASE_URL).
_schema_initialized: bool = False


def database_url() -> str:
    """Resolve the gateway's database URL.

    Default: ``sqlite+aiosqlite:///data/gateway.db`` (dev). Production
    deployments override via ``GATEWAY_DATABASE_URL`` to point at a
    shared Postgres instance — that's how horizontal scaling works
    after this sprint.
    """
    return os.getenv(
        "GATEWAY_DATABASE_URL",
        "sqlite+aiosqlite:///data/gateway.db",
    )


def get_engine() -> AsyncEngine:
    """Lazy-initialised async engine. One per process."""
    global _engine
    if _engine is None:
        url = database_url()
        connect_args: Dict[str, Any] = {}
        engine_kwargs: Dict[str, Any] = {}
        if url.startswith("sqlite"):
            connect_args["check_same_thread"] = False
        else:
            # aiosqlite doesn't accept pool sizing/health-check kwargs —
            # only apply them to real connection-pooled backends (Postgres).
            engine_kwargs.update(
                pool_pre_ping=True,
                pool_size=10,
                max_overflow=20,
                pool_recycle=1800,
            )
        _engine = create_async_engine(
            url, echo=False, future=True, connect_args=connect_args, **engine_kwargs,
        )
        if url.startswith("sqlite"):
            # SQLite disables FK enforcement by default; enable it per
            # connection so ON DELETE CASCADE and FK constraints work.
            from sqlalchemy import event

            @event.listens_for(_engine.sync_engine, "connect")
            def _set_sqlite_pragma(dbapi_conn, _record):
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA foreign_keys=ON")
                # busy_timeout: a concurrent writer past the driver default gets
                # `database is locked` as a raw 500; this makes it WAIT instead.
                # journal_mode=WAL was tried here and REVERTED: WAL is a property
                # of the database FILE, not the connection, and its snapshot-read
                # semantics made a just-written row invisible to another
                # connection — which surfaced as a job 404 (KeyError: 'state')
                # and a changed artifact hash in the full-suite run.
                # default waits up to 5s instead of raising a raw
                # "database is locked" 500.
                cur.execute("PRAGMA busy_timeout=5000")
                cur.close()

    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            get_engine(), expire_on_commit=False,
        )
    return _session_factory


async def init_database() -> None:
    """Create all tables on first run. Idempotent.

    Called from the gateway's FastAPI lifespan and lazily from
    ``session_scope`` on first use so test contexts that bypass the
    lifespan (e.g. unit tests that import a router directly) still
    get a working DB. Production deployments should run Alembic
    migrations instead — ``create_all`` is the dev / test fallback."""
    global _schema_initialized
    engine = get_engine()
    async with engine.begin() as conn:
        if engine.dialect.name == "sqlite":
            # Without the write lock, two requests that come first together both find no tables, and one fails (BUG-726).
            await conn.exec_driver_sql("BEGIN IMMEDIATE")
        await conn.run_sync(Base.metadata.create_all)
    _schema_initialized = True
    logger.info("api_gateway persistence ready (url=%s)", database_url())


async def close_database() -> None:
    """Dispose the engine on shutdown."""
    global _engine, _session_factory, _schema_initialized
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_factory = None
        _schema_initialized = False


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Yield a session inside a transaction. Commits on success,
    rolls back on exception.

    Lazily initialises the schema on first call — fixes the test
    failure mode where unit tests import a router but don't run the
    lifespan, so the persistence tables never get created. Idempotent
    via the ``_schema_initialized`` flag."""
    global _schema_initialized
    if not _schema_initialized:
        await init_database()
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


# ── Repository — async CRUD methods ──────────────────────────────────


# Per the audit and the original module: query_history cap = 200,
# saved_queries cap = 500 PER WORKSPACE. Centralise the magic numbers
# here so the repository owns the policy.
QUERY_HISTORY_CAP = 200
SAVED_QUERIES_PER_WORKSPACE_CAP = 500
# S50: chat messages capped per (workspace, session); pipelines per workspace.
CHAT_MESSAGES_PER_SESSION_CAP = 100
PIPELINES_PER_WORKSPACE_CAP = 200


def _row_to_history_dict(row: QueryHistoryRow) -> Dict[str, Any]:
    """Translate ORM row → wire dict (matches historic in-memory shape)."""
    return {
        "id": row.id,
        "prompt": row.prompt,
        "sql": row.sql,
        "status": row.status,
        "rows": row.rows,
        "executionTime": row.execution_time,
        "timestamp": row.timestamp,
    }


def _row_to_saved_query_dict(row: SavedQueryRow) -> Dict[str, Any]:
    """Translate ORM row → wire dict. ``schedule_json`` decodes back
    into the schedule dict the API contract exposes."""
    out: Dict[str, Any] = {
        "id": row.id,
        "workspace_id": row.workspace_id,
        "name": row.name,
        "sql": row.sql,
        "prompt": row.prompt,
        "starred": bool(row.starred),
        "created_at": row.created_at,
        "created_ts": row.created_ts,
        "updated_at": row.updated_at,
    }
    if row.schedule_json:
        try:
            out["schedule"] = json.loads(row.schedule_json)
        except json.JSONDecodeError:
            logger.warning(
                "saved_query %s has malformed schedule_json; ignoring", row.id,
            )
    if row.next_run_at is not None:
        out["next_run_at"] = row.next_run_at
    for key in ("last_run_at", "last_success_at", "schedule_set_at", "late_slot_at"):
        if getattr(row, key) is not None:
            out[key] = getattr(row, key)
    return out


# ── Query history ──


async def insert_query_history(record: Dict[str, Any]) -> None:
    """Persist one query-history record + evict the oldest beyond the
    200-row cap. Atomic inside one transaction."""
    async with session_scope() as s:
        row = QueryHistoryRow(
            id=record["id"],
            workspace_id=record.get("workspace_id"),
            prompt=record.get("prompt", "") or "",
            sql=record.get("sql", "") or "",
            status=record.get("status", "success"),
            rows=int(record.get("rows", 0) or 0),
            execution_time=float(record.get("executionTime", 0.0) or 0.0),
            timestamp=record.get(
                "timestamp",
                datetime.now(timezone.utc).isoformat(),
            ),
            created_ts=time.time(),
        )
        s.add(row)
        await s.flush()
        # Cap eviction: keep the 200 newest rows OF THIS WORKSPACE. BUG-233: the cap
        # was global, so one tenant saving 200 queries evicted every other tenant's
        # history. Postgres + SQLite both support the subquery pattern.
        wsid = record.get("workspace_id")
        in_ws = (
            QueryHistoryRow.workspace_id.is_(None) if wsid is None
            else QueryHistoryRow.workspace_id == wsid
        )
        keep_ids_q = (
            select(QueryHistoryRow.id)
            .where(in_ws)
            .order_by(QueryHistoryRow.created_ts.desc())
            .limit(QUERY_HISTORY_CAP)
        )
        keep_ids = (await s.execute(keep_ids_q)).scalars().all()
        if keep_ids:
            await s.execute(
                delete(QueryHistoryRow).where(in_ws).where(
                    QueryHistoryRow.id.notin_(keep_ids),
                ),
            )


async def list_query_history(
    *,
    workspace_id: str,
    limit: int = 50,
    status_filter: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Newest-first slice of the history, scoped to ``workspace_id``.
    ``status_filter`` is an exact-match constraint (or 'all' / None to
    skip filtering)."""
    async with session_scope() as s:
        stmt = (
            select(QueryHistoryRow)
            .where(QueryHistoryRow.workspace_id == workspace_id)
            .order_by(QueryHistoryRow.created_ts.desc())
        )
        if status_filter and status_filter != "all":
            stmt = stmt.where(QueryHistoryRow.status == status_filter)
        stmt = stmt.limit(limit)
        rows = (await s.execute(stmt)).scalars().all()
        return [_row_to_history_dict(r) for r in rows]


# ── Saved queries ──


async def insert_saved_query(record: Dict[str, Any]) -> Dict[str, Any]:
    """Insert + enforce the 500-per-workspace cap.

    Returns the wire-shape dict (so endpoints can return it without a
    second roundtrip)."""
    workspace_id = record.get("workspace_id") or "default"
    async with session_scope() as s:
        row = SavedQueryRow(
            id=record["id"],
            workspace_id=workspace_id,
            name=record.get("name", "") or "",
            sql=record.get("sql", "") or "",
            prompt=record.get("prompt"),
            starred=bool(record.get("starred", False)),
            created_at=record["created_at"],
            created_ts=float(record["created_ts"]),
            updated_at=record["updated_at"],
            schedule_json=(
                json.dumps(record["schedule"], sort_keys=True, separators=(",", ":"))
                if record.get("schedule") is not None
                else None
            ),
            next_run_at=record.get("next_run_at"),
            last_run_at=record.get("last_run_at"),
            last_success_at=record.get("last_success_at"),
            schedule_set_at=record.get("schedule_set_at"),
            late_slot_at=record.get("late_slot_at"),
        )
        s.add(row)
        await s.flush()
        # Cap eviction PER WORKSPACE.
        keep_ids_q = (
            select(SavedQueryRow.id)
            .where(SavedQueryRow.workspace_id == workspace_id)
            .order_by(SavedQueryRow.created_ts.desc())
            .limit(SAVED_QUERIES_PER_WORKSPACE_CAP)
        )
        keep_ids = (await s.execute(keep_ids_q)).scalars().all()
        if keep_ids:
            await s.execute(
                delete(SavedQueryRow)
                .where(SavedQueryRow.workspace_id == workspace_id)
                .where(SavedQueryRow.id.notin_(keep_ids)),
            )
        return _row_to_saved_query_dict(row)


async def list_saved_queries(workspace_id: str) -> List[Dict[str, Any]]:
    """Workspace-filtered list, starred-first then newest-first.
    Returns the wire dict shape."""
    async with session_scope() as s:
        stmt = (
            select(SavedQueryRow)
            .where(SavedQueryRow.workspace_id == workspace_id)
            .order_by(
                SavedQueryRow.starred.desc(),
                SavedQueryRow.created_ts.desc(),
            )
        )
        rows = (await s.execute(stmt)).scalars().all()
        return [_row_to_saved_query_dict(r) for r in rows]


async def get_saved_query(
    query_id: str, workspace_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch one saved query by id. When ``workspace_id`` is set the
    fetch is workspace-filtered (private endpoints). When None the
    fetch is unscoped (the public share-token endpoint)."""
    async with session_scope() as s:
        stmt = select(SavedQueryRow).where(SavedQueryRow.id == query_id)
        if workspace_id is not None:
            stmt = stmt.where(SavedQueryRow.workspace_id == workspace_id)
        row = (await s.execute(stmt)).scalar_one_or_none()
        return _row_to_saved_query_dict(row) if row is not None else None


async def claim_saved_query_run(query_id: str, due_next_run_at: str, new_next_run_at: Optional[str]) -> bool:
    """Atomically move a due saved query's next_run_at on, True only for the one caller
    that did (BUG-368). Every gateway worker runs the scheduler tick against the same
    database; the run belongs to whichever worker's compare-and-set lands first."""
    async with session_scope() as s:
        result = await s.execute(
            update(SavedQueryRow)
            .where(SavedQueryRow.id == query_id)
            .where(SavedQueryRow.next_run_at == due_next_run_at)
            .values(next_run_at=new_next_run_at)
        )
        return result.rowcount == 1


async def claim_late_slot(query_id: str, previous_slot: Optional[str], slot: str) -> bool:
    """Atomically record that ``slot`` was found late, True only for the one caller that
    did. Same compare-and-set as claim_saved_query_run: under several workers, or after
    a restart, the alert and the re-run for a slot happen once (ADR-002 phase 2a)."""
    column = SavedQueryRow.late_slot_at
    async with session_scope() as s:
        result = await s.execute(
            update(SavedQueryRow)
            .where(SavedQueryRow.id == query_id)
            .where(column.is_(None) if previous_slot is None else column == previous_slot)
            .values(late_slot_at=slot)
        )
        return result.rowcount == 1


async def start_freshness_clock(query_id: str, at: str) -> None:
    """Give a scheduled query that predates freshness tracking a reference time. It has
    no recorded success, and alerting on it from nothing would be a guess."""
    async with session_scope() as s:
        await s.execute(
            update(SavedQueryRow)
            .where(SavedQueryRow.id == query_id)
            .where(SavedQueryRow.schedule_set_at.is_(None))
            .where(SavedQueryRow.last_success_at.is_(None))
            .values(schedule_set_at=at)
        )


async def update_saved_query(
    query_id: str, workspace_id: str, fields: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Apply a partial update + bump updated_at. Returns the post-
    update wire dict (or None if the row doesn't exist / wrong ws)."""
    async with session_scope() as s:
        stmt = (
            select(SavedQueryRow)
            .where(SavedQueryRow.id == query_id)
            .where(SavedQueryRow.workspace_id == workspace_id)
        )
        row = (await s.execute(stmt)).scalar_one_or_none()
        if row is None:
            return None
        for key in ("name", "starred", "schedule", "next_run_at", "last_run_at",
                    "last_success_at", "schedule_set_at"):
            if key in fields:
                if key == "schedule":
                    v = fields[key]
                    row.schedule_json = (
                        json.dumps(v, sort_keys=True, separators=(",", ":"))
                        if v is not None else None
                    )
                else:
                    setattr(row, key, fields[key])
        row.updated_at = fields.get(
            "updated_at",
            datetime.now(timezone.utc).isoformat(),
        )
        await s.flush()
        return _row_to_saved_query_dict(row)


async def delete_saved_query(query_id: str, workspace_id: str) -> bool:
    """Delete + cascade-revoke share tokens. Returns False if the row
    didn't exist in the requested workspace."""
    async with session_scope() as s:
        # Confirm the row exists in the workspace before delete.
        stmt = (
            select(SavedQueryRow.id)
            .where(SavedQueryRow.id == query_id)
            .where(SavedQueryRow.workspace_id == workspace_id)
        )
        existing = (await s.execute(stmt)).scalar_one_or_none()
        if existing is None:
            return False
        # Cascade-revoke any share tokens. The FK has ondelete=CASCADE
        # so SQLite/Postgres will do this automatically, but we run
        # an explicit DELETE for the SQLite dialect which sometimes
        # ignores FK constraints unless explicitly enabled.
        await s.execute(
            delete(ShareTokenRow).where(
                ShareTokenRow.saved_query_id == query_id,
            ),
        )
        await s.execute(
            delete(SavedQueryRow).where(SavedQueryRow.id == query_id),
        )
        return True


# ── Share tokens ──


async def get_or_create_share_token(query_id: str) -> str:
    """Idempotent: returns the existing token for this query_id or
    mints a new one. The endpoint-level workspace check happens before
    this call — by the time we're here we already trust the caller."""
    async with session_scope() as s:
        existing = (
            await s.execute(
                select(ShareTokenRow.token).where(
                    ShareTokenRow.saved_query_id == query_id,
                ),
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing
        token = secrets.token_urlsafe(24)
        s.add(ShareTokenRow(token=token, saved_query_id=query_id))
        return token


async def lookup_share_token(token: str) -> Optional[str]:
    """Return the saved_query_id this token points at, or None."""
    async with session_scope() as s:
        return (
            await s.execute(
                select(ShareTokenRow.saved_query_id).where(
                    ShareTokenRow.token == token,
                ),
            )
        ).scalar_one_or_none()


async def revoke_share_tokens_for_query(query_id: str) -> int:
    """Delete every token pointing at a query — O(log n) via the
    saved_query_id index. Returns the row-count deleted (useful for
    audit telemetry)."""
    async with session_scope() as s:
        result = await s.execute(
            delete(ShareTokenRow).where(
                ShareTokenRow.saved_query_id == query_id,
            ),
        )
        return result.rowcount or 0


async def revoke_one_share_token(token: str) -> None:
    """Delete a specific token (used when a public-share lookup hits a
    dangling token whose target query was deleted)."""
    async with session_scope() as s:
        await s.execute(
            delete(ShareTokenRow).where(ShareTokenRow.token == token),
        )


# ── File metadata (Sprint P-2a) ──


# File extensions DuckDB can count cheaply. .xlsx / .xls require the
# `excel` extension which isn't always loaded; they're counted as 0
# rows to match the legacy in-line behaviour (which also returned 0).
_COUNTABLE_SUFFIXES = {".csv", ".json", ".parquet"}
_TRACKED_SUFFIXES = {".csv", ".json", ".parquet", ".xlsx", ".xls"}


def _count_rows_via_duckdb(file_path: str, suffix: str) -> int:
    """Run COUNT(*) on a single file via a fresh in-memory DuckDB.

    Synchronous CPU/IO-bound work — callers MUST run via
    ``asyncio.to_thread`` so the event loop stays responsive. Returns
    0 on any error (matches the legacy endpoint's silent-failure
    behaviour — a corrupt file in the upload dir shouldn't take
    down the dashboard).
    """
    if suffix not in _COUNTABLE_SUFFIXES:
        return 0
    try:
        import duckdb

        from shared.sql_identifiers import quote_literal

        path_lit = quote_literal(file_path.replace("\\", "/"))
        con = duckdb.connect(":memory:")
        try:
            if suffix == ".csv":
                stmt = f"SELECT COUNT(*) FROM read_csv_auto({path_lit})"
            elif suffix == ".parquet":
                stmt = f"SELECT COUNT(*) FROM read_parquet({path_lit})"
            elif suffix == ".json":
                stmt = f"SELECT COUNT(*) FROM read_json_auto({path_lit})"
            else:  # pragma: no cover — guarded by _COUNTABLE_SUFFIXES
                return 0
            return int(con.execute(stmt).fetchone()[0])
        finally:
            con.close()
    except Exception as exc:
        logger.warning("duckdb count failed for %s: %s", file_path, exc)
        return 0


async def index_file_metadata(file_path: str) -> Optional[Dict[str, Any]]:
    """Compute + upsert metadata for one file. Idempotent.

    Returns the upserted wire dict, or None if the file no longer
    exists on disk (in which case the cached row is also pruned).

    Callers should invoke this from a background task — the COUNT(*)
    call is offloaded to a worker thread so the event loop stays
    free for other requests.
    """
    import asyncio as _asyncio
    from pathlib import Path as _Path

    p = _Path(file_path)
    # TODO(s3-mode): file-metadata indexing is filesystem-based; an
    # s3:// duckdb_uri will not exist locally so stats won't populate
    # under AURA_STORAGE_BACKEND=s3. Tracked as an S45 follow-up.
    if not p.exists() or not p.is_file():
        # File deleted between request and indexing — prune the
        # cached row if one exists.
        await prune_missing_file_metadata([file_path])
        return None

    suffix = p.suffix.lower()
    if suffix not in _TRACKED_SUFFIXES:
        return None

    size_bytes = p.stat().st_size
    mtime = p.stat().st_mtime
    row_count = await _asyncio.to_thread(
        _count_rows_via_duckdb, str(p.resolve()), suffix,
    )
    now = datetime.now(timezone.utc).isoformat()

    async with session_scope() as s:
        existing = (
            await s.execute(
                select(FileMetadataRow).where(
                    FileMetadataRow.file_path == str(p.resolve()),
                ),
            )
        ).scalar_one_or_none()
        if existing is None:
            row = FileMetadataRow(
                file_path=str(p.resolve()),
                file_name=p.name,
                file_suffix=suffix,
                row_count=row_count,
                size_bytes=size_bytes,
                mtime=mtime,
                last_indexed_at=now,
            )
            s.add(row)
        else:
            existing.row_count = row_count
            existing.size_bytes = size_bytes
            existing.mtime = mtime
            existing.last_indexed_at = now
            existing.file_name = p.name
            existing.file_suffix = suffix
        await s.flush()
        return {
            "file_path": str(p.resolve()),
            "file_name": p.name,
            "file_suffix": suffix,
            "row_count": row_count,
            "size_bytes": size_bytes,
            "mtime": mtime,
            "last_indexed_at": now,
        }


async def list_file_metadata() -> List[Dict[str, Any]]:
    """Return every cached file metadata row. Used by the dashboard
    stats endpoint to aggregate file_count + total_rows in O(files)
    instead of the legacy O(files × rows) per-request DuckDB scan."""
    async with session_scope() as s:
        rows = (await s.execute(select(FileMetadataRow))).scalars().all()
        return [
            {
                "file_path": r.file_path,
                "file_name": r.file_name,
                "file_suffix": r.file_suffix,
                "row_count": r.row_count,
                "size_bytes": r.size_bytes,
                "mtime": r.mtime,
                "last_indexed_at": r.last_indexed_at,
            }
            for r in rows
        ]


async def prune_missing_file_metadata(paths: List[str]) -> int:
    """Delete metadata rows for files no longer on disk. Returns the
    count pruned (useful for telemetry)."""
    if not paths:
        return 0
    async with session_scope() as s:
        result = await s.execute(
            delete(FileMetadataRow).where(FileMetadataRow.file_path.in_(paths)),
        )
        return result.rowcount or 0


async def refresh_stale_file_metadata(upload_dir: str) -> Dict[str, int]:
    """Walk the upload directory and re-index anything stale.

    A row is "stale" if (a) it's not in the cache yet, or (b) the
    on-disk ``mtime`` differs from the cached value. Also prunes
    rows whose files have been deleted.

    Designed for the 60s background refresh tick. Returns a dict
    with counts so the caller can emit telemetry."""
    from pathlib import Path as _Path

    upload_path = _Path(upload_dir)
    if not upload_path.exists() or not upload_path.is_dir():
        return {"indexed": 0, "skipped": 0, "pruned": 0}

    # Snapshot on-disk state once. Recurse: uploads are stored
    # per-workspace at <upload_dir>/<workspace_id>/<file>, so a flat
    # iterdir() would only see the workspace subdirectories and index
    # nothing (the dashboard-stats "0 files" bug).
    on_disk: Dict[str, float] = {}
    for f in upload_path.rglob("*"):
        if not f.is_file() or f.suffix.lower() not in _TRACKED_SUFFIXES:
            continue
        # Skip internal cache dirs (e.g. .aura_header_cache) — they hold
        # derived artifacts, not user datasets, and must not inflate counts.
        if any(part.startswith(".") for part in f.relative_to(upload_path).parts[:-1]):
            continue
        try:
            on_disk[str(f.resolve())] = f.stat().st_mtime
        except OSError:
            continue

    # Compare against cache.
    cached = {r["file_path"]: r["mtime"] for r in await list_file_metadata()}

    # Re-index files whose mtime differs (or that aren't cached yet).
    indexed = 0
    skipped = 0
    for path, mtime in on_disk.items():
        if cached.get(path) == mtime:
            skipped += 1
            continue
        await index_file_metadata(path)
        indexed += 1

    # Prune cache entries for files no longer on disk -- but only those under the
    # directory just scanned. BUG-383: the cache holds every tenant's rows, and GET
    # /dashboard/stats scans ONE tenant's directory, so this pruned every other
    # tenant's rows (and they then pruned that tenant's).
    scanned_root = str(upload_path.resolve())

    def _under_scanned_root(path: str) -> bool:
        try:
            return os.path.commonpath([os.path.abspath(path), scanned_root]) == scanned_root
        except ValueError:  # different drive (Windows) -> not under it
            return False

    missing = [p for p in cached if p not in on_disk and _under_scanned_root(p)]
    pruned = await prune_missing_file_metadata(missing)

    return {"indexed": indexed, "skipped": skipped, "pruned": pruned}


# ── Schema context (Sprint P-2b) ──


def compute_schema_fingerprint(upload_dirs: List[str]) -> str:
    """SHA-256 of (sorted dir × filename × mtime) for the given dirs.

    Mirrors the fingerprint logic inside ``shared/data_utils.py`` so
    staleness checks here align with the in-process cache key. Returns
    an empty string when all dirs are missing or empty (no files to
    hash).
    """
    import hashlib
    from pathlib import Path as _Path

    _TRACKED = {".csv", ".json", ".parquet", ".xlsx", ".xls"}
    parts: List[str] = []
    for d in sorted(upload_dirs):
        p = _Path(d)
        if not p.exists() or not p.is_dir():
            continue
        for f in sorted(p.iterdir()):
            if not f.is_file() or f.suffix.lower() not in _TRACKED:
                continue
            try:
                parts.append(f"{d}/{f.name}/{f.stat().st_mtime:.3f}")
            except OSError:
                continue
    if not parts:
        return ""
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:64]


async def get_schema_context(fingerprint: str) -> Optional[Dict[str, Any]]:
    """Return the cached context for ``fingerprint``, or None on miss."""
    if not fingerprint:
        return None
    async with session_scope() as s:
        row = (
            await s.execute(
                select(SchemaContextRow).where(
                    SchemaContextRow.fingerprint == fingerprint,
                ),
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        try:
            return json.loads(row.context_json)
        except json.JSONDecodeError:
            logger.warning("schema_context row %s has malformed JSON", fingerprint)
            return None


async def get_any_schema_context() -> Optional[Dict[str, Any]]:
    """Return the most recently indexed schema context regardless of
    fingerprint. Used as a cold-start fallback when the caller doesn't
    know the current fingerprint yet."""
    async with session_scope() as s:
        row = (
            await s.execute(
                select(SchemaContextRow).order_by(
                    SchemaContextRow.last_indexed_at.desc(),
                ).limit(1),
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        try:
            return json.loads(row.context_json)
        except json.JSONDecodeError:
            logger.warning("schema_context (any) has malformed JSON")
            return None


async def upsert_schema_context(fingerprint: str, context: Dict[str, Any]) -> None:
    """Upsert the schema context for ``fingerprint``.

    Callers are responsible for computing the fingerprint via
    ``compute_schema_fingerprint`` before calling this. The ``context``
    dict must be JSON-serialisable (tables, relationships, context_text).
    """
    if not fingerprint:
        return
    now = datetime.now(timezone.utc).isoformat()
    async with session_scope() as s:
        existing = (
            await s.execute(
                select(SchemaContextRow).where(
                    SchemaContextRow.fingerprint == fingerprint,
                ),
            )
        ).scalar_one_or_none()
        if existing is None:
            s.add(SchemaContextRow(
                fingerprint=fingerprint,
                context_json=json.dumps(context, separators=(",", ":")),
                last_indexed_at=now,
            ))
        else:
            existing.context_json = json.dumps(context, separators=(",", ":"))
            existing.last_indexed_at = now
        await s.flush()


async def refresh_schema_context(upload_dirs: List[str]) -> bool:
    """Compute the full schema context (with LLM enrichment) for
    ``upload_dirs`` in a worker thread and persist it to the DB.

    Returns True if a context was stored, False if there were no
    tracked files. Designed to be called as an ``asyncio.create_task``
    from the upload hook and the background refresh loop — never blocks
    the caller.

    A fresh in-memory DuckDB connection is opened + closed inside the
    worker thread so the caller's connection state is unaffected.
    """
    import asyncio as _asyncio
    from pathlib import Path as _Path

    fingerprint = compute_schema_fingerprint(upload_dirs)
    if not fingerprint:
        return False

    def _build() -> Dict[str, Any]:
        try:
            from shared.data_utils import build_schema_context_cached as _bsc
            from shared.duckdb_factory import new_connection
        except ImportError as exc:
            logger.warning("schema_context refresh skipped — missing dep: %s", exc)
            return {}

        tenant = _Path(upload_dirs[0]).name if upload_dirs else None
        con = new_connection()
        try:
            import asyncio as _aio
            loop = _aio.new_event_loop()
            try:
                return loop.run_until_complete(_bsc(con, tenant, use_llm=True))
            finally:
                loop.close()
        except Exception as exc:
            logger.warning("schema_context full build failed: %s", exc)
            return {}
        finally:
            con.close()

    ctx = await _asyncio.to_thread(_build)
    if not ctx:
        return False
    await upsert_schema_context(fingerprint, ctx)
    logger.debug("schema_context refreshed (fingerprint=%s…)", fingerprint[:8])
    return True


# ── Lineage edge helpers (Sprint P-2c) ───────────────────────────────


def _extract_tables(sql: str) -> set:
    """Return lower-cased table names referenced in *sql*. Best effort."""
    try:
        import sqlglot
        from sqlglot import exp
    except ImportError:  # pragma: no cover
        return set()
    try:
        parsed = sqlglot.parse(sql, error_level="ignore")
    except Exception:
        return set()
    tables: set = set()
    for statement in parsed or []:
        if statement is None:
            continue
        # BUG-498: a WITH-clause name is not a physical table, a table function
        # (read_csv_auto(...)) parses as a Table with an empty name, and a.orders /
        # b.orders are two different upstream tables.
        cte_names = {cte.alias_or_name.lower() for cte in statement.find_all(exp.CTE) if cte.alias_or_name}
        for table in statement.find_all(exp.Table):
            name = getattr(table, "name", None)
            if not name or name.startswith("__"):
                continue
            qualifier = [p for p in (table.catalog, table.db) if p]
            if not qualifier and name.lower() in cte_names:
                continue
            tables.add(".".join(qualifier + [name]).lower())
    return tables


async def upsert_lineage_edges(
    saved_query_id: str,
    workspace_id: str,
    sql: str,
) -> None:
    """Parse *sql*, extract table references, and persist as lineage edges.

    Called as an asyncio.create_task from create_saved_query so it never
    blocks the HTTP response. Safe to call multiple times — deletes all
    existing edges for the query before re-inserting (idempotent)."""
    table_names = _extract_tables(sql)
    async with session_scope() as session:
        await session.execute(
            delete(LineageEdgeRow).where(
                LineageEdgeRow.saved_query_id == saved_query_id
            )
        )
        if table_names:
            ts = time.time()
            session.add_all([
                LineageEdgeRow(
                    table_name=t,
                    saved_query_id=saved_query_id,
                    workspace_id=workspace_id,
                    updated_at=ts,
                )
                for t in table_names
            ])


async def list_lineage_edges(workspace_id: str) -> List[Dict[str, Any]]:
    """Return all cached (table_name, saved_query_id) edges for a workspace."""
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(LineageEdgeRow).where(
                    LineageEdgeRow.workspace_id == workspace_id
                )
            )
        ).scalars().all()
        return [
            {"table_name": r.table_name, "saved_query_id": r.saved_query_id}
            for r in rows
        ]


# ── Chat messages (S50) ──


import uuid as _uuid


def _row_to_chat_dict(row: "ChatMessageRow") -> Dict[str, Any]:
    """ORM row → wire dict (matches the historic ChatHistoryEntry shape)."""
    out: Dict[str, Any] = {
        "id": row.id,
        "type": row.type,
        "content": row.content,
        "timestamp": row.timestamp,
    }
    if row.metadata_json:
        try:
            out["metadata"] = json.loads(row.metadata_json)
        except json.JSONDecodeError:
            logger.warning("chat_message %s has malformed metadata_json", row.id)
    return out


async def insert_chat_message(workspace_id: str, record: Dict[str, Any]) -> Dict[str, Any]:
    """Persist one chat message; evict beyond the per-session cap."""
    session_id = record["session_id"]
    async with session_scope() as s:
        row = ChatMessageRow(
            id=record.get("id") or str(_uuid.uuid4())[:12],
            workspace_id=workspace_id,
            session_id=session_id,
            type=record.get("type", "user"),
            content=record.get("content", "") or "",
            metadata_json=(
                json.dumps(record["metadata"], separators=(",", ":"))
                if record.get("metadata") is not None else None
            ),
            timestamp=record.get("timestamp") or datetime.now(timezone.utc).isoformat(),
            created_ts=time.time(),
        )
        s.add(row)
        await s.flush()
        keep_ids = (await s.execute(
            select(ChatMessageRow.id)
            .where(ChatMessageRow.workspace_id == workspace_id)
            .where(ChatMessageRow.session_id == session_id)
            .order_by(ChatMessageRow.created_ts.desc())
            .limit(CHAT_MESSAGES_PER_SESSION_CAP)
        )).scalars().all()
        if keep_ids:
            await s.execute(
                delete(ChatMessageRow)
                .where(ChatMessageRow.workspace_id == workspace_id)
                .where(ChatMessageRow.session_id == session_id)
                .where(ChatMessageRow.id.notin_(keep_ids))
            )
        return _row_to_chat_dict(row)


async def list_chat_messages(workspace_id: str, session_id: str) -> List[Dict[str, Any]]:
    """Oldest-first messages for one (tenant, session)."""
    async with session_scope() as s:
        rows = (await s.execute(
            select(ChatMessageRow)
            .where(ChatMessageRow.workspace_id == workspace_id)
            .where(ChatMessageRow.session_id == session_id)
            .order_by(ChatMessageRow.created_ts.asc())
        )).scalars().all()
        return [_row_to_chat_dict(r) for r in rows]


async def list_chat_sessions(workspace_id: str) -> List[Dict[str, Any]]:
    """Distinct sessions for a tenant, most-recent-first. Answers
    'where do the chats live' and enables a future conversation sidebar."""
    async with session_scope() as s:
        rows = (await s.execute(
            select(
                ChatMessageRow.session_id,
                func.max(ChatMessageRow.created_ts).label("last_ts"),
                func.count().label("n"),
            )
            .where(ChatMessageRow.workspace_id == workspace_id)
            .group_by(ChatMessageRow.session_id)
            .order_by(func.max(ChatMessageRow.created_ts).desc())
        )).all()
        return [
            {"session_id": r[0], "last_ts": r[1], "message_count": r[2]}
            for r in rows
        ]


# ── Pipelines (S50) ──


def _row_to_pipeline_list_dict(row: "PipelineRow") -> Dict[str, Any]:
    """ORM row → list-view dict (matches the historic /pipeline/list shape)."""
    return {
        "id": row.id,
        "name": row.name,
        "description": row.description,
        "source": row.source_label,
        "steps": row.step_count,
        "sink": row.sink_type,
        "status": row.status,
        "created_at": row.created_at,
        "tags": json.loads(row.tags_json) if row.tags_json else [],
    }


# ── Synthetic-data jobs (BUG-430) ─────────────────────────────────────

async def insert_synthetic_job(record: Dict[str, Any]) -> None:
    async with session_scope() as s:
        s.add(SyntheticJobRow(
            job_id=record["job_id"], workspace_id=record["workspace_id"],
            status=record["status"], record_json=json.dumps(record, default=str),
            created_ts=float(record["created_at"]), updated_ts=float(record["created_at"]),
        ))


async def update_synthetic_job(job_id: str, fields: Dict[str, Any], updated_ts: float) -> None:
    """Merge *fields* into the stored record. No-op for an unknown id."""
    async with session_scope() as s:
        row = (await s.execute(
            select(SyntheticJobRow).where(SyntheticJobRow.job_id == job_id)
        )).scalar_one_or_none()
        if row is None:
            return
        record = {**json.loads(row.record_json), **fields}
        row.record_json = json.dumps(record, default=str)
        row.status = record.get("status", row.status)
        row.updated_ts = updated_ts


async def get_synthetic_job(job_id: str, workspace_id: str) -> Optional[Dict[str, Any]]:
    async with session_scope() as s:
        row = (await s.execute(
            select(SyntheticJobRow)
            .where(SyntheticJobRow.job_id == job_id)
            .where(SyntheticJobRow.workspace_id == workspace_id)
        )).scalar_one_or_none()
        return json.loads(row.record_json) if row is not None else None


async def list_synthetic_jobs(workspace_id: str, limit: int = 200) -> List[Dict[str, Any]]:
    """Newest first, bounded."""
    async with session_scope() as s:
        rows = (await s.execute(
            select(SyntheticJobRow)
            .where(SyntheticJobRow.workspace_id == workspace_id)
            .order_by(SyntheticJobRow.created_ts.desc())
            .limit(limit)
        )).scalars().all()
        return [json.loads(r.record_json) for r in rows]


# ── Workspaces (BUG-494) ──────────────────────────────────────────────

def _workspace_dict(row: "WorkspaceRow") -> Dict[str, Any]:
    return {
        "id": row.id, "name": row.name, "description": row.description,
        "created_at": row.created_at, "updated_at": row.updated_at, "tenant_id": row.tenant_id,
    }


def _workspace_owned_by(tenant_id: Optional[str]):
    return WorkspaceRow.tenant_id.is_(None) if tenant_id is None else WorkspaceRow.tenant_id == tenant_id


async def insert_workspace(record: Dict[str, Any]) -> None:
    async with session_scope() as s:
        s.add(WorkspaceRow(**record))


async def list_workspaces(tenant_id: Optional[str]) -> List[Dict[str, Any]]:
    async with session_scope() as s:
        rows = (await s.execute(
            select(WorkspaceRow).where(_workspace_owned_by(tenant_id))
        )).scalars().all()
        return [_workspace_dict(r) for r in rows]


async def update_workspace(
    workspace_id: str, tenant_id: Optional[str], fields: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Apply *fields* to the tenant's workspace; ``None`` when it has no such workspace."""
    async with session_scope() as s:
        row = (await s.execute(
            select(WorkspaceRow)
            .where(WorkspaceRow.id == workspace_id)
            .where(_workspace_owned_by(tenant_id))
        )).scalar_one_or_none()
        if row is None:
            return None
        for key, value in fields.items():
            setattr(row, key, value)
        return _workspace_dict(row)


async def delete_workspace(workspace_id: str, tenant_id: Optional[str]) -> bool:
    async with session_scope() as s:
        result = await s.execute(
            delete(WorkspaceRow)
            .where(WorkspaceRow.id == workspace_id)
            .where(_workspace_owned_by(tenant_id))
        )
        return (result.rowcount or 0) > 0


async def save_pipeline(record: Dict[str, Any]) -> Dict[str, Any]:
    """Upsert a pipeline by id within its workspace; cap per workspace on insert."""
    workspace_id = record["workspace_id"]
    now = record.get("updated_at") or datetime.now(timezone.utc).isoformat()
    async with session_scope() as s:
        existing = (await s.execute(
            select(PipelineRow)
            .where(PipelineRow.id == record["id"])
            .where(PipelineRow.workspace_id == workspace_id)
        )).scalar_one_or_none()
        if existing is None:
            # BUG-331: the id comes from the client and is the table's whole primary
            # key. An id another workspace already holds (an imported or copied
            # pipeline JSON) hit the primary-key constraint -- an HTTP 500, which also
            # told the caller that id exists elsewhere. This workspace's copy gets a
            # fresh id instead; the response carries it.
            taken = (await s.execute(
                select(PipelineRow.id).where(PipelineRow.id == record["id"])
            )).scalar_one_or_none()
            if taken is not None:
                fresh = f"pipe_{secrets.token_hex(4)}"
                record = {**record, "id": fresh,
                          "definition": {**record["definition"], "id": fresh}}
        fields = dict(
            name=record.get("name", "") or "",
            description=record.get("description"),
            definition_json=json.dumps(record["definition"], separators=(",", ":")),
            status=record.get("status", "draft"),
            source_label=record.get("source_label", "") or "",
            sink_type=record.get("sink_type", "") or "",
            step_count=int(record.get("step_count", 0) or 0),
            tags_json=json.dumps(record.get("tags") or []),
            updated_at=now,
        )
        if existing is None:
            s.add(PipelineRow(
                id=record["id"],
                workspace_id=workspace_id,
                created_at=record.get("created_at") or now,
                created_ts=time.time(),
                **fields,
            ))
            await s.flush()
            keep_ids = (await s.execute(
                select(PipelineRow.id)
                .where(PipelineRow.workspace_id == workspace_id)
                .order_by(PipelineRow.created_ts.desc())
                .limit(PIPELINES_PER_WORKSPACE_CAP)
            )).scalars().all()
            if keep_ids:
                await s.execute(
                    delete(PipelineRow)
                    .where(PipelineRow.workspace_id == workspace_id)
                    .where(PipelineRow.id.notin_(keep_ids))
                )
        else:
            for k, v in fields.items():
                setattr(existing, k, v)
            await s.flush()
        return {"id": record["id"], "name": fields["name"]}


async def list_pipelines(workspace_id: str) -> List[Dict[str, Any]]:
    """Newest-first list of the caller-tenant's pipelines (list-view shape)."""
    async with session_scope() as s:
        rows = (await s.execute(
            select(PipelineRow)
            .where(PipelineRow.workspace_id == workspace_id)
            .order_by(PipelineRow.created_ts.desc())
        )).scalars().all()
        return [_row_to_pipeline_list_dict(r) for r in rows]


async def get_pipeline(
    pipeline_id: str, workspace_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Return the full pipeline definition dict. Scoped when ``workspace_id``
    is set (private endpoints); unscoped when None (trusted webhook path) —
    mirrors ``get_saved_query``."""
    async with session_scope() as s:
        stmt = select(PipelineRow).where(PipelineRow.id == pipeline_id)
        if workspace_id is not None:
            stmt = stmt.where(PipelineRow.workspace_id == workspace_id)
        row = (await s.execute(stmt)).scalar_one_or_none()
        if row is None:
            return None
        try:
            return json.loads(row.definition_json)
        except json.JSONDecodeError:
            logger.warning("pipeline %s has malformed definition_json", pipeline_id)
            return None


async def get_pipeline_workspace_id(pipeline_id: str) -> Optional[str]:
    """Return the workspace_id a pipeline belongs to, without loading (and
    JSON-parsing) its full definition.

    BUG-035: the webhook-triggered execution path (inbound_hooks.py's
    _fire_pipeline) has no Request to read the caller's verified tenant
    from — get_pipeline() itself returns the pipeline's raw definition_json
    (the Pipeline model dump), which carries no workspace_id field. This is
    the additive lookup that lets that path recover the owning workspace id
    and derive a storage tenant from it via
    api_gateway.routers.workspaces.tenant_from_workspace_id.
    """
    async with session_scope() as s:
        return (await s.execute(
            select(PipelineRow.workspace_id).where(PipelineRow.id == pipeline_id)
        )).scalar_one_or_none()


async def delete_pipeline(pipeline_id: str, workspace_id: str) -> bool:
    """Delete a pipeline within its workspace. False if not found there."""
    async with session_scope() as s:
        existing = (await s.execute(
            select(PipelineRow.id)
            .where(PipelineRow.id == pipeline_id)
            .where(PipelineRow.workspace_id == workspace_id)
        )).scalar_one_or_none()
        if existing is None:
            return False
        await s.execute(delete(PipelineRow).where(PipelineRow.id == pipeline_id))
        return True


# ── Test-only helper ──


async def reset_all_for_tests() -> None:
    """Drop + recreate every gateway table. Used by tests that need a
    fresh slate. NEVER call this from production code — it nukes user
    data."""
    global _schema_initialized
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    _schema_initialized = True


__all__ = [
    "Base",
    "QueryHistoryRow",
    "SavedQueryRow",
    "ShareTokenRow",
    "FileMetadataRow",
    "QUERY_HISTORY_CAP",
    "SAVED_QUERIES_PER_WORKSPACE_CAP",
    "database_url",
    "get_engine",
    "get_session_factory",
    "init_database",
    "close_database",
    "insert_query_history",
    "list_query_history",
    "insert_saved_query",
    "list_saved_queries",
    "get_saved_query",
    "update_saved_query",
    "delete_saved_query",
    "get_or_create_share_token",
    "lookup_share_token",
    "revoke_share_tokens_for_query",
    "revoke_one_share_token",
    "index_file_metadata",
    "list_file_metadata",
    "prune_missing_file_metadata",
    "refresh_stale_file_metadata",
    "compute_schema_fingerprint",
    "get_schema_context",
    "get_any_schema_context",
    "upsert_schema_context",
    "refresh_schema_context",
    "upsert_lineage_edges",
    "list_lineage_edges",
    "ChatMessageRow",
    "PipelineRow",
    "CHAT_MESSAGES_PER_SESSION_CAP",
    "PIPELINES_PER_WORKSPACE_CAP",
    "insert_chat_message",
    "list_chat_messages",
    "list_chat_sessions",
    "save_pipeline",
    "list_pipelines",
    "get_pipeline",
    "delete_pipeline",
    "reset_all_for_tests",
]


# ── Dashboards (durable replacement for the in-memory list) ──────────

_MAX_DASHBOARDS_PER_WS = 200


def _row_to_dashboard_dict(row: "DashboardRow") -> Dict[str, Any]:
    """Wire shape, identical to what the old in-memory store returned so the
    router's response contract is unchanged."""
    try:
        tiles = json.loads(row.tiles_json) if row.tiles_json else []
    except ValueError:
        # A corrupt tiles blob must not take down the whole dashboard list;
        # surface the dashboard with no tiles rather than 500-ing the page.
        logger.warning("dashboard %s has unparseable tiles_json", row.id)
        tiles = []
    return {
        "id": row.id,
        "workspace_id": row.workspace_id,
        "name": row.name,
        "description": row.description,
        "tiles": tiles,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


async def list_dashboards(workspace_id: str) -> List[Dict[str, Any]]:
    """Workspace-filtered, newest-first."""
    async with session_scope() as s:
        stmt = (
            select(DashboardRow)
            .where(DashboardRow.workspace_id == workspace_id)
            .order_by(DashboardRow.created_ts.desc())
        )
        rows = (await s.execute(stmt)).scalars().all()
        return [_row_to_dashboard_dict(r) for r in rows]


async def get_dashboard(dashboard_id: str, workspace_id: str) -> Optional[Dict[str, Any]]:
    """Workspace-filtered fetch. Returns None for another workspace's id so
    the caller answers 404 — never 403, which would confirm the id exists."""
    async with session_scope() as s:
        stmt = (
            select(DashboardRow)
            .where(DashboardRow.id == dashboard_id)
            .where(DashboardRow.workspace_id == workspace_id)
        )
        row = (await s.execute(stmt)).scalar_one_or_none()
        return _row_to_dashboard_dict(row) if row is not None else None


async def insert_dashboard(record: Dict[str, Any]) -> Dict[str, Any]:
    """Persist a new dashboard and trim the workspace to its cap."""
    async with session_scope() as s:
        row = DashboardRow(
            id=record["id"],
            workspace_id=record["workspace_id"],
            name=record["name"],
            description=record.get("description"),
            tiles_json=json.dumps(record.get("tiles") or []),
            created_at=record["created_at"],
            created_ts=float(record["created_ts"]),
            updated_at=record["updated_at"],
        )
        s.add(row)
        await s.flush()

        # Cap per workspace, oldest-first, mirroring the saved-query library.
        stale = (await s.execute(
            select(DashboardRow.id)
            .where(DashboardRow.workspace_id == record["workspace_id"])
            .order_by(DashboardRow.created_ts.desc())
            .offset(_MAX_DASHBOARDS_PER_WS),
        )).scalars().all()
        for old_id in stale:
            await s.execute(delete(DashboardRow).where(DashboardRow.id == old_id))
        return _row_to_dashboard_dict(row)


async def update_dashboard(
    dashboard_id: str, workspace_id: str, fields: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Partial update + updated_at bump. None when absent or wrong workspace."""
    async with session_scope() as s:
        stmt = (
            select(DashboardRow)
            .where(DashboardRow.id == dashboard_id)
            .where(DashboardRow.workspace_id == workspace_id)
        )
        row = (await s.execute(stmt)).scalar_one_or_none()
        if row is None:
            return None
        if fields.get("name") is not None:
            row.name = fields["name"]
        if "description" in fields:
            row.description = fields["description"]
        if fields.get("tiles") is not None:
            row.tiles_json = json.dumps(fields["tiles"])
        row.updated_at = datetime.now(timezone.utc).isoformat()
        await s.flush()
        return _row_to_dashboard_dict(row)


async def delete_dashboard(dashboard_id: str, workspace_id: str) -> bool:
    """True when a row in this workspace was actually removed."""
    async with session_scope() as s:
        result = await s.execute(
            delete(DashboardRow)
            .where(DashboardRow.id == dashboard_id)
            .where(DashboardRow.workspace_id == workspace_id),
        )
        return bool(result.rowcount)


# ── Connections (tenant-scoped, credentials encrypted at rest) ───────

def _row_to_connection_dict(row: "ConnectionRow") -> Dict[str, Any]:
    """Wire shape. Deliberately omits password_encrypted — the secret must
    never ride out on a response, and callers that genuinely need it go
    through get_connection_secret() so the decrypt is explicit."""
    return {
        "id": row.id,
        "workspace_id": row.workspace_id,
        "name": row.name,
        "type": row.type,
        "host": row.host,
        "port": row.port,
        "database": row.database,
        "username": row.username,
        "ssl": bool(row.ssl),
        "is_active": bool(row.is_active),
        "last_tested": row.last_tested,
        "table_count": row.table_count or 0,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


async def list_connections(workspace_id: str) -> List[Dict[str, Any]]:
    """Workspace-filtered, newest-first. The missing filter here was the leak."""
    async with session_scope() as s:
        stmt = (
            select(ConnectionRow)
            .where(ConnectionRow.workspace_id == workspace_id)
            .order_by(ConnectionRow.created_ts.desc())
        )
        rows = (await s.execute(stmt)).scalars().all()
        return [_row_to_connection_dict(r) for r in rows]


async def get_connection(connection_id: str, workspace_id: str) -> Optional[Dict[str, Any]]:
    """None for another workspace's id, so the router answers 404 rather than
    403 — a 403 would confirm the connection exists."""
    async with session_scope() as s:
        stmt = (
            select(ConnectionRow)
            .where(ConnectionRow.id == connection_id)
            .where(ConnectionRow.workspace_id == workspace_id)
        )
        row = (await s.execute(stmt)).scalar_one_or_none()
        return _row_to_connection_dict(row) if row is not None else None


async def get_connection_secret(connection_id: str, workspace_id: str) -> Optional[str]:
    """Decrypted password for opening a real connection, or None when the
    connection has no stored credential. Separate from get_connection so the
    plaintext is only produced where it is actually needed."""
    from shared.credentials import decrypt_secret

    async with session_scope() as s:
        stmt = (
            select(ConnectionRow.password_encrypted)
            .where(ConnectionRow.id == connection_id)
            .where(ConnectionRow.workspace_id == workspace_id)
        )
        token = (await s.execute(stmt)).scalar_one_or_none()
    return decrypt_secret(token) if token else None


async def get_connection_extra(connection_id: str, workspace_id: str) -> Dict[str, Any]:
    """Decrypted connector-specific settings, or {} when none were stored.
    Like get_connection_secret, kept off the wire dict so the plaintext (e.g. a
    service-account key) is only produced where a connection is being opened."""
    from shared.credentials import decrypt_secret

    async with session_scope() as s:
        stmt = (
            select(ConnectionRow.config_encrypted)
            .where(ConnectionRow.id == connection_id)
            .where(ConnectionRow.workspace_id == workspace_id)
        )
        token = (await s.execute(stmt)).scalar_one_or_none()
    return json.loads(decrypt_secret(token)) if token else {}


async def insert_connection(
    record: Dict[str, Any], password: Optional[str], extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Persist a connection, encrypting the password if one was supplied.

    ``password`` is passed separately from ``record`` so a plaintext secret
    can never be sitting in the same dict that gets logged or returned.
    """
    from shared.credentials import encrypt_secret

    async with session_scope() as s:
        row = ConnectionRow(
            id=record["id"],
            workspace_id=record["workspace_id"],
            name=record["name"],
            type=record["type"],
            host=record.get("host"),
            port=record.get("port"),
            database=record.get("database"),
            username=record.get("username"),
            password_encrypted=encrypt_secret(password) if password else None,
            config_encrypted=encrypt_secret(json.dumps(extra)) if extra else None,
            ssl=bool(record.get("ssl", False)),
            is_active=False,
            last_tested=None,
            table_count=0,
            created_at=record["created_at"],
            created_ts=float(record["created_ts"]),
            updated_at=record["updated_at"],
        )
        s.add(row)
        await s.flush()
        return _row_to_connection_dict(row)


async def update_connection_status(
    connection_id: str, workspace_id: str, *,
    is_active: bool, last_tested: str, table_count: int = 0,
) -> Optional[Dict[str, Any]]:
    """Record the outcome of a connection test."""
    async with session_scope() as s:
        stmt = (
            select(ConnectionRow)
            .where(ConnectionRow.id == connection_id)
            .where(ConnectionRow.workspace_id == workspace_id)
        )
        row = (await s.execute(stmt)).scalar_one_or_none()
        if row is None:
            return None
        row.is_active = is_active
        row.last_tested = last_tested
        row.table_count = table_count
        row.updated_at = datetime.now(timezone.utc).isoformat()
        await s.flush()
        return _row_to_connection_dict(row)


async def delete_connection(connection_id: str, workspace_id: str) -> bool:
    """True when a row in this workspace was actually removed."""
    async with session_scope() as s:
        result = await s.execute(
            delete(ConnectionRow)
            .where(ConnectionRow.id == connection_id)
            .where(ConnectionRow.workspace_id == workspace_id),
        )
        return bool(result.rowcount)
