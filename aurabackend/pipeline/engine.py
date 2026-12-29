"""
Pipeline Execution Engine
=========================
Executes a Pipeline definition: reads source → applies processing → writes sink.

Uses DuckDB as the in-process SQL engine for transforms.  Reads from / writes to
multiple source/sink types via the existing AURA connector system.

Thread-safe: each execution gets its own DuckDB connection.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from pipeline import fill_missing, step_values
from pipeline.models import (
    STEP_SETTINGS,
    Pipeline,
    PipelineRun,
    PipelineSink,
    PipelineSource,
    PipelineStatus,
    ProcessingStep,
    SinkType,
    SourceType,
    StepType,
)

logger = logging.getLogger("aura.pipeline.engine")


# Not only output files: the DuckDB sink's tables and the rows UASR held back are in here
# too. A deployment points it at a volume; inside a container it is deleted with it (BUG-675).
OUTPUT_DIR = os.getenv("AURA_PIPELINE_OUTPUT_ROOT") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "processed",
)
os.makedirs(OUTPUT_DIR, exist_ok=True)

# The DuckDB sink's tables live in one database file per tenant (BUG-279).
DUCKDB_SINK_FILE = "pipeline_tables.duckdb"
_duckdb_sink_lock = threading.Lock()


def tenant_output_dir(tenant: Optional[str]) -> Path:
    return Path(OUTPUT_DIR) / tenant_slug(tenant)


_SAFE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _sanitize_id(name: str) -> str:
    """Make a string safe for use as a SQL identifier."""
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", name)
    if cleaned and cleaned[0].isdigit():
        cleaned = f"_{cleaned}"
    return cleaned or "col"


# BUG-288: a run had no bound at all, on the one worker every tenant shares.
MAX_PIPELINE_STEPS = 50
MAX_CONCURRENT_RUNS_PER_TENANT = 3
TRANSFORM_TIMEOUT_SECONDS = 300.0
# DuckDB's default is 80% of system RAM; past this it spills to disk instead.
RUN_MEMORY_LIMIT = "512MB"
_PG_SINK_BATCH_ROWS = 10_000

_active_runs: Dict[Optional[str], int] = {}

_SERVER_PATH = re.compile(r"""(?:[A-Za-z]:[\\/]|/(?=[\w.\-]+/))[^\s'"]*""")


async def run_steps(conn: Any, transform: Callable[[], str]) -> str:
    """Build and run the steps' SQL in a thread, for ``TRANSFORM_TIMEOUT_SECONDS`` at most.

    The deployment runs one uvicorn worker: on the event loop either half would freeze every
    concurrent request (a fill step scans its input while the SQL is built).
    """
    from shared.duckdb_factory import run_interruptible

    try:
        return await run_interruptible(conn, transform, TRANSFORM_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        raise ValueError(
            f"The pipeline's steps ran for more than {TRANSFORM_TIMEOUT_SECONDS:.0f} seconds and were stopped"
        ) from None


def _client_error(exc: BaseException) -> str:
    """What a failed run tells the caller in ``run.error`` (BUG-284).

    ``run.error`` used to be ``str(exc)`` for every exception, and both the sync
    response and the SSE stream return it: asyncpg/driver text with internal hosts
    and ports, and absolute server paths from a failed read or COPY.

    The engine's own errors are written for the caller and pass through. A DuckDB
    error is about the caller's own SQL and columns -- they cannot fix a step without
    it -- so it is kept with server paths removed. Anything else is logged in full
    and reported generically.
    """
    import duckdb

    if isinstance(exc, AuraError):
        return exc.message
    if type(exc) is ValueError or isinstance(exc, (FileNotFoundError, ConnectionError)):
        return str(exc)
    if isinstance(exc, duckdb.Error):
        return _SERVER_PATH.sub("<path>", str(exc))[:1000]
    return "Pipeline execution failed; the details are in the server log"


def _typed_arrow_table(columns: List[str], rows: List[Dict[str, Any]]) -> Any:
    """Rows from an external source as an Arrow table that keeps each column's type.

    BUG-280: these rows used to be loaded as all-VARCHAR, so a filter, sort or MIN/MAX
    on a numeric or date column compared text ('95' > '100') and returned wrong rows
    with a SUCCESS status. A column whose values Arrow cannot give one type to (mixed
    types, UUIDs, nested JSON) is still loaded as text, as every column was before.
    """
    import pyarrow as pa

    arrays = []
    for c in columns:
        values = [r.get(c) for r in rows]
        nested = any(isinstance(v, (dict, list)) for v in values)
        arr = text_column(values) if nested else arrow_column(values)
        arrays.append(arr.cast(pa.string()) if pa.types.is_null(arr.type) else arr)
    # Source column names are kept as they are, like a file source's (BUG-286).
    return pa.Table.from_arrays(arrays, names=[str(c) for c in columns])


MAX_AUTO_NAMED_OUTPUTS = 50


def _prune_auto_named_outputs(tenant_dir: str) -> None:
    """Keep only the newest auto-named outputs in a tenant's output directory.

    BUG-289: a run with no ``file_name`` writes a fresh ``pipeline_output_<run_id>``
    file and nothing ever deleted one, so a scheduled or repeated pipeline filled the
    volume every tenant shares. Files the caller named are left alone -- a re-run
    overwrites those in place.
    """
    try:
        auto = [
            os.path.join(tenant_dir, name) for name in os.listdir(tenant_dir)
            if name.startswith("pipeline_output_run_")
        ]
        auto.sort(key=os.path.getmtime, reverse=True)
        for path in auto[MAX_AUTO_NAMED_OUTPUTS:]:
            os.remove(path)
    except OSError as exc:
        logger.warning("[Pipeline] Could not prune old outputs in %s: %s", tenant_dir, exc)


# Aliased, not reimplemented. This file had its own _q() that doubled quotes
# but skipped the NUL-byte rejection added to shared/sql_identifiers.py during
# the SQL-injection hardening — so two of the three "quote an identifier"
# implementations in this repo silently missed that guard while the third had
# it. Aliasing covers every existing call site without touching them.
from shared.connector_policy import open_connector  # noqa: E402
from shared.db_tls import tls_settings  # noqa: E402
from shared.db_values import arrow_column, text_column  # noqa: E402
from shared.exceptions import AuraError  # noqa: E402
from shared.sql_expression_guard import validate_sql_expression as _validate_expression  # noqa: E402
from shared.sql_identifiers import quote_identifier as _q  # noqa: E402
from shared.sql_identifiers import quote_literal  # noqa: E402

_MAX_SOURCE_ROWS = 100_000

# What an aggregate or pivot step may call. The name stands where quoting cannot protect it,
# so anything else is refused, not spliced (BUG-122, BUG-184).
_AGGREGATE_FUNCTIONS = frozenset({
    "SUM", "AVG", "COUNT", "MIN", "MAX", "MEDIAN", "MODE",
    "STDDEV", "STDDEV_POP", "STDDEV_SAMP", "VARIANCE", "VAR_POP", "VAR_SAMP",
    "FIRST", "LAST", "ANY_VALUE", "STRING_AGG", "ARRAY_AGG", "BOOL_AND", "BOOL_OR",
})
# Those that go by the size of the values.
_CALCULATIONS = frozenset({
    "SUM", "AVG", "MIN", "MAX", "MEDIAN",
    "STDDEV", "STDDEV_POP", "STDDEV_SAMP", "VARIANCE", "VAR_POP", "VAR_SAMP",
})
from shared.storage.base import tenant_slug  # noqa: E402


def quarantine_table_name(pipeline_id: str) -> str:
    """ADR-002 phase 2b: the per-pipeline table that holds a run's quarantined rows."""
    return f"_aura_quarantine_{_sanitize_id(pipeline_id)}"


def write_quarantine(conn: Any, pipeline_id: str, tenant: Optional[str]) -> None:
    """Append this run's quarantined rows to ``_aura_quarantine_<pipeline_id>``.

    The table lives in the tenant's own pipeline_tables.duckdb (BUG-279), next to
    the DuckDB sink's tables, so one tenant can never see another's held rows. The
    rows are streamed in record batches, never materialised whole.
    """
    from pipeline.heal import QUARANTINE_STAGE
    from shared.duckdb_factory import new_connection

    table = quarantine_table_name(pipeline_id)
    tenant_dir = os.path.join(OUTPUT_DIR, tenant_slug(tenant))
    os.makedirs(tenant_dir, exist_ok=True)
    reader = conn.execute(f"SELECT * FROM {QUARANTINE_STAGE}").to_arrow_reader(10_000)
    with _duckdb_sink_lock:
        out = new_connection(os.path.join(tenant_dir, DUCKDB_SINK_FILE))
        try:
            out.execute(
                f"CREATE TABLE IF NOT EXISTS {_q(table)} (run_id VARCHAR, source VARCHAR, "
                "row_index BIGINT, reason VARCHAR, original_row VARCHAR, quarantined_at TIMESTAMP)")
            out.register("aura_quarantined_rows", reader)
            out.execute(f"INSERT INTO {_q(table)} SELECT * FROM aura_quarantined_rows")
        finally:
            out.close()
    logger.info("[Pipeline:%s] Quarantined rows written to %s", pipeline_id, table)


def _locked_source_connection(uri: Optional[str], alias: str) -> Any:
    """The connection a DUCKDB source's own SQL runs on (BUG-189): the tenant's .duckdb
    file at ``uri`` attached READ_ONLY as ``alias`` (nothing attached when ``uri`` is
    None), cut off from the filesystem and network before any of that SQL runs. The
    run's connection cannot be used: it keeps file access until every source is loaded.
    The caller closes it."""
    from shared.duckdb_factory import lock_down_connection, new_connection

    con = new_connection()
    try:
        # The budget the query had when it ran on the run's own connection.
        con.execute(f"SET memory_limit={quote_literal(RUN_MEMORY_LIMIT)}")
        # The rows cross into the run as Arrow; without this a SUM arrives as
        # DECIMAL(38,0), a UUID as text and a TIMETZ without its offset.
        con.execute("SET arrow_lossless_conversion=true")
        if uri is not None:
            # BUG-597: without TYPE, DuckDB sniffs the file and attaches a SQLite database
            # through the sqlite_scanner extension (autoloaded, even auto-installed) before
            # the lockdown below; sqlite_scan then reads any SQLite file through SQLite's own
            # I/O, which enable_external_access=false does not cover. Only a DuckDB file.
            con.execute(f"ATTACH {quote_literal(uri)} AS {_q(alias)} (TYPE duckdb, READ_ONLY)")
        lock_down_connection(con)
    except BaseException:
        con.close()
        raise
    return con


def _source_error(exc: BaseException) -> ValueError:
    """What the caller is told when a DUCKDB source fails (BUG-189): DuckDB's message
    without its echo of the query and without server paths. A refused file, URL or
    ATTACH gets a fixed message, so not even the path the query named comes back."""
    import duckdb

    if isinstance(exc, duckdb.PermissionException):
        return ValueError(
            "DuckDB source refused: it may read only the tables in its own database file "
            "(connection.database); file, URL and ATTACH access is disabled"
        )
    message = " ".join(str(exc).split("\nLINE ", 1)[0].split())
    return ValueError(f"DuckDB source failed: {_SERVER_PATH.sub('<path>', message)[:1000]}")


class PipelineEngine:
    """Executes Pipeline definitions using DuckDB.

    Stateless (S50): pipeline storage moved to the durable, tenant-scoped
    gateway persistence layer (api_gateway/persistence.py). The engine only
    executes a passed definition, so it is safe to instantiate per call and
    correct across replicas.
    """

    # ── Execute ───────────────────────────────────────────────────────

    async def execute(
        self,
        pipeline: Pipeline,
        preview_only: bool = False,
        preview_limit: int = 50,
        source_progress_cb: Optional[Callable[[int, Optional[int]], Awaitable[None]]] = None,
        tenant: Optional[str] = None,
    ) -> PipelineRun:
        """
        Run the full pipeline: Source → Process → Sink.
        Returns a PipelineRun with results/metadata.

        ``tenant``: the caller's tenant id — e.g.
        ``api_gateway.routers.workspaces._request_tenant(request)`` — used to
        scope FILE and external-file DUCKDB sources through the active
        ``shared.storage`` ``StorageBackend`` (BUG-035; mirrors etl.py's
        endpoints). ``None`` resolves to the backend's shared "default"
        tenant bucket, matching an unauthenticated request's upload target.
        Callers with no request context (CLI, tests) may omit it.
        """
        from shared.duckdb_factory import lock_down_connection, new_connection

        t0 = time.perf_counter()
        run = PipelineRun(pipeline_id=pipeline.id)
        # new_connection() (not a bare duckdb.connect) so the active storage
        # backend gets to configure_duckdb() this connection — S3 mode needs
        # httpfs installed + its secret registered before a FILE/DUCKDB
        # source's s3:// URI can be read at all.
        if _active_runs.get(tenant, 0) >= MAX_CONCURRENT_RUNS_PER_TENANT:
            from datetime import datetime, timezone
            run.status = PipelineStatus.FAILED
            run.error = (
                f"{MAX_CONCURRENT_RUNS_PER_TENANT} pipeline runs are already in progress; "
                "try again when one finishes"
            )
            run.finished_at = datetime.now(timezone.utc).isoformat()
            return run
        _active_runs[tenant] = _active_runs.get(tenant, 0) + 1

        conn = new_connection()
        healer = None

        try:
            if len(pipeline.steps) > MAX_PIPELINE_STEPS:
                raise ValueError(
                    f"A pipeline may have at most {MAX_PIPELINE_STEPS} steps; this one has {len(pipeline.steps)}"
                )
            await asyncio.to_thread(conn.execute, f"SET memory_limit={quote_literal(RUN_MEMORY_LIMIT)}")

            # ── 1. LOAD SOURCE ────────────────────────────────────────
            source_table = await self._load_source(conn, pipeline.source, source_progress_cb, tenant)
            logger.info(f"[Pipeline:{pipeline.id}] Source loaded as '{source_table}'")

            # Count source rows
            src_count = (await asyncio.to_thread(
                lambda: conn.execute(f"SELECT COUNT(*) FROM {_q(source_table)}").fetchone()
            ))[0]
            run.rows_read = src_count

            # Source columns
            src_cols = [desc[0] for desc in (await asyncio.to_thread(
                conn.execute, f"SELECT * FROM {_q(source_table)} LIMIT 0"
            )).description]
            run.columns_in = src_cols

            # ADR-002 phase 2b: every source is healed after it loads and before any
            # transform reads it. A preview writes no sink, and must not register a
            # baseline or count as a batch for the post-heal canary, so it is not healed.
            if not preview_only:
                healer = self._new_healer(conn, pipeline, run, tenant)
                await healer.heal_table(source_table, source_table)

            # ── 2. LOAD JOIN SOURCES (BUG-084) ────────────────────────
            # A JOIN step's second source must be loaded into the same
            # connection under its own table name before the CTE chain
            # references it -- loading is async/blocking I/O, so it can't
            # happen inside the (sync) SQL-building pass below.
            join_tables = await self.load_join_sources(conn, pipeline.steps, tenant, healer)

            # BUG-276: every table the run needs is now materialised in `conn`, and what
            # runs next is step SQL written by the caller or an LLM. The expression
            # guard in front of it is a blocklist and was bypassable (a double-quoted
            # path, or a string literal after a comma, is a DuckDB replacement scan
            # that reads any local file -- including another tenant's uploads). Cut
            # the connection off from the filesystem and network instead; the sink
            # writes through a separate connection.
            await asyncio.to_thread(lock_down_connection, conn)

            # ── 3. BUILD PROCESSING SQL ───────────────────────────────
            def _transform() -> str:
                table, run.sql_generated, run.steps_executed, run.steps_skipped = self._build_processing_sql(
                    conn, source_table, pipeline.steps, join_tables
                )
                logger.debug("[Pipeline:%s] SQL:\n%s", pipeline.id, run.sql_generated)  # holds values of the data
                conn.execute(run.sql_generated)
                return table

            final_table = await run_steps(conn, _transform)

            # Get output metadata
            out_count = (await asyncio.to_thread(
                lambda: conn.execute(f"SELECT COUNT(*) FROM {_q(final_table)}").fetchone()
            ))[0]
            out_cols = [desc[0] for desc in (await asyncio.to_thread(
                conn.execute, f"SELECT * FROM {_q(final_table)} LIMIT 0"
            )).description]
            run.rows_written = out_count
            run.columns_out = out_cols

            # Preview rows
            preview_rows = await asyncio.to_thread(
                lambda: conn.execute(f"SELECT * FROM {_q(final_table)} LIMIT {preview_limit}").fetchall()
            )
            col_descs = [desc[0] for desc in (await asyncio.to_thread(
                conn.execute, f"SELECT * FROM {_q(final_table)} LIMIT 0"
            )).description]
            run.preview_data = [dict(zip(col_descs, row)) for row in preview_rows]

            # ── 3. WRITE SINK (unless preview_only) ───────────────────
            if not preview_only:
                # Quarantined rows are kept before the sink is written, so a sink
                # failure cannot lose the record of what was held aside (ADR-002).
                if healer is not None and healer.quarantined:
                    await asyncio.to_thread(self._write_quarantine, conn, pipeline.id, tenant)
                    healer.quarantine_table = quarantine_table_name(pipeline.id)
                await self._write_sink(conn, final_table, pipeline.sink, run, tenant)
            else:
                logger.info(f"[Pipeline:{pipeline.id}] Preview-only, skipping sink write")

            run.status = (
                PipelineStatus.DEGRADED if healer is not None and healer.degraded
                else PipelineStatus.SUCCESS
            )

        except Exception as exc:
            logger.error(f"[Pipeline:{pipeline.id}] Execution failed: {exc}", exc_info=True)
            run.status = PipelineStatus.FAILED
            run.error = _client_error(exc)
        finally:
            if healer is not None:
                run.heal = healer.summary()
            run.duration_ms = (time.perf_counter() - t0) * 1000
            from datetime import datetime, timezone
            run.finished_at = datetime.now(timezone.utc).isoformat()
            conn.close()
            if _active_runs.get(tenant, 0) <= 1:
                _active_runs.pop(tenant, None)
            else:
                _active_runs[tenant] -= 1

        return run

    # ── Heal (ADR-002 phase 2b) ───────────────────────────────────────

    @staticmethod
    def _new_healer(conn: Any, pipeline: Pipeline, run: PipelineRun, tenant: Optional[str]) -> Any:
        from pipeline.heal import RunHealer

        # BUG-562's mechanism: UASR is called AS the pipeline's tenant, so its baselines,
        # drift state and canary watches are that tenant's alone.
        return RunHealer.for_tenant(conn, tenant, "service:pipeline_engine",
                                    pipeline_id=pipeline.id, run_id=run.run_id)

    def _write_quarantine(self, conn: Any, pipeline_id: str, tenant: Optional[str]) -> None:
        write_quarantine(conn, pipeline_id, tenant)

    # ── Source Loading ────────────────────────────────────────────────

    async def _load_source(
        self,
        conn: Any,
        source: PipelineSource,
        progress_cb: Optional[Callable[[int, Optional[int]], Awaitable[None]]] = None,
        tenant: Optional[str] = None,
        table_name: str = "source_data",
    ) -> str:
        """Load source data into DuckDB and return the table name.

        ``table_name``: defaults to "source_data" (the primary source's
        historical fixed name). A JOIN step's second source (BUG-084) must
        load under a distinct name, since both sources share one connection
        and every loader below otherwise hardcodes this same name.
        """
        # _load_file_source (a network LLM call via smart_load_file) and
        # _load_duckdb_source (ATTACH + CREATE TABLE AS on a large external
        # file) both block; the deployment runs one uvicorn worker, so
        # running either inline would freeze every concurrent request for
        # its duration (same reasoning as the conn.execute calls below).
        if source.type == SourceType.FILE:
            return await asyncio.to_thread(self._load_file_source, conn, source, tenant, table_name)
        elif source.type in (SourceType.POSTGRESQL, SourceType.MYSQL):
            return await self._load_db_source(conn, source, table_name)
        elif source.type == SourceType.DUCKDB:
            return await asyncio.to_thread(self._load_duckdb_source, conn, source, tenant, table_name)
        elif source.type == SourceType.KAFKA:
            return await self._load_kafka_source(conn, source, progress_cb, table_name)
        else:
            raise ValueError(f"Unsupported source type: {source.type}")

    def _load_file_source(
        self, conn: Any, source: PipelineSource, tenant: Optional[str] = None, table_name: str = "source_data",
    ) -> str:
        """Load a CSV/Parquet/JSON file into DuckDB with smart header detection.

        BUG-035: reads through the active StorageBackend (mirrors
        api_gateway/routers/etl.py's etl_execute/etl_preview_source) instead
        of a local-filesystem-only path, so this works under both
        AURA_STORAGE_BACKEND=local and =s3. safe_object_name() is the
        path-traversal guard — same containment guarantee _resolve_in_dir
        used to provide, enforced at the layer the backend itself owns.
        """
        from shared.data_utils import smart_load_file
        from shared.storage import get_storage_backend
        from shared.storage.base import safe_object_name

        fname = source.file_name
        if not fname:
            raise ValueError("File source requires file_name")

        backend = get_storage_backend()
        try:
            safe_name = safe_object_name(fname)
        except ValueError:
            raise ValueError(f"Invalid source file name: {fname}")
        if not backend.exists(tenant, safe_name):
            raise FileNotFoundError(f"Source file not found: {fname}")
        duckdb_uri = backend.duckdb_uri(tenant, safe_name)

        smart_load_file(conn, duckdb_uri, table_name, use_llm=True)
        return table_name

    async def _load_db_source(self, conn: Any, source: PipelineSource, table_name: str = "source_data") -> str:
        """Load data from PostgreSQL/MySQL into DuckDB via connector."""
        from connectors import ConnectorConfig, MySQLConnector, PostgreSQLConnector
        from connectors import SourceType as CSourceType

        cfg = source.connection or {}
        src_type = CSourceType.POSTGRESQL if source.type == SourceType.POSTGRESQL else CSourceType.MYSQL
        connector_cls = PostgreSQLConnector if source.type == SourceType.POSTGRESQL else MySQLConnector

        # host=cfg.get("host"): no localhost default -- an omitted host is refused.
        connector = await open_connector(source.type.value, ConnectorConfig(
            source_type=src_type,
            name="pipeline_source",
            host=cfg.get("host"),
            port=cfg.get("port"),
            username=cfg.get("username", "postgres"),
            password=cfg.get("password", ""),
            database=cfg.get("database", "postgres"),
            **tls_settings(cfg),
        ), files_root=None, build=connector_cls)

        connected = await connector.connect()
        if not connected:
            raise ConnectionError(f"Cannot connect to {source.type.value} source. {connector.connect_error}")

        try:
            query = source.query or f"SELECT * FROM {await connector.table_reference(source.table)}"
            # Ask for one row more than the cap so an over-large source is detected
            # rather than silently truncated; let query errors surface instead of
            # being reported as "no data" (BUG-192).
            rows = await connector.execute_query(
                query, limit=_MAX_SOURCE_ROWS + 1, raise_errors=True
            )
        finally:
            await connector.disconnect()

        if not rows:
            raise ValueError("Source query returned no data")
        if len(rows) > _MAX_SOURCE_ROWS:
            raise ValueError(
                f"Source has more than {_MAX_SOURCE_ROWS:,} rows; narrow the query "
                "(add a WHERE or LIMIT) instead of loading a truncated copy"
            )

        columns = list(rows[0].keys())

        def _create_and_insert() -> None:
            conn.register("external_source_rows", _typed_arrow_table(columns, rows))
            conn.execute(f"CREATE TABLE {_q(table_name)} AS SELECT * FROM external_source_rows")
            conn.unregister("external_source_rows")

        # Same reasoning as _load_source's dispatch: the per-row insert
        # loop blocks the sole uvicorn worker for its whole duration.
        await asyncio.to_thread(_create_and_insert)

        return table_name

    async def _load_kafka_source(
        self,
        conn: Any,
        source: PipelineSource,
        progress_cb: Optional[Callable[[int, Optional[int]], Awaitable[None]]] = None,
        table_name: str = "source_data",
    ) -> str:
        """Consume a bounded batch from a Kafka topic into DuckDB."""
        from shared.kafka_client import consume_batch

        cfg = source.connection or {}
        rows = await consume_batch(cfg, progress_cb=progress_cb)
        if not rows:
            raise ValueError(
                f"Kafka topic '{cfg.get('topic', '?')}' returned no messages "
                f"within timeout_ms={cfg.get('timeout_ms', 5000)}"
            )

        # Union of keys across rows → stable column set
        columns: List[str] = []
        seen = set()
        for r in rows:
            for k in r.keys():
                if k not in seen:
                    seen.add(k)
                    columns.append(k)

        def _create_and_insert() -> None:
            conn.register("external_source_rows", _typed_arrow_table(columns, rows))
            conn.execute(f"CREATE TABLE {_q(table_name)} AS SELECT * FROM external_source_rows")
            conn.unregister("external_source_rows")

        # Same reasoning as _load_db_source's dispatch: the per-row insert
        # loop blocks the sole uvicorn worker for its whole duration.
        await asyncio.to_thread(_create_and_insert)

        logger.info("[Pipeline] Kafka source loaded %d rows from %s", len(rows), cfg.get("topic"))
        return table_name

    def _load_duckdb_source(
        self, conn: Any, source: PipelineSource, tenant: Optional[str] = None, table_name: str = "source_data",
    ) -> str:
        """Load a table of, or a SELECT over, the tenant's .duckdb file named in
        source.connection["database"] (attached as ``ext_<table_name>``), or a
        SELECT over no file at all.

        Without the ATTACH, ``source.table``/``source.query`` were
        evaluated against the fresh empty ``:memory:`` connection
        execute() opens, so any real external table raised
        "Catalog Error: Table with name X does not exist!" even though
        the table exists on disk.

        BUG-035: db_path is resolved through the active StorageBackend, same
        as a FILE source. DuckDB's ATTACH has no equivalent of read_csv_auto
        reading an s3:// URI directly for a full external database file —
        that's a materially larger feature (S3 range reads over the whole
        .duckdb file format) than this router-level storage-routing fix, so
        it stays deferred under S3 mode; see the "://" check below.

        BUG-189: the source's SQL used to run on ``conn`` itself, which still has
        filesystem and network access while sources load, so a query -- or a view
        stored in the uploaded file -- could read any server file (the environment,
        signing keys, every tenant's data), ATTACH another tenant's database or COPY
        to disk. It runs on a connection of its own, holding only this file and
        locked before the SQL runs; the rows reach ``conn`` as Arrow.
        """
        import duckdb

        from shared.storage import get_storage_backend
        from shared.storage.base import safe_object_name

        cfg = source.connection or {}
        db_path = cfg.get("database") or cfg.get("path")

        uri = None
        if db_path:
            # SECURITY: db_path is user input (pipeline definition).
            # safe_object_name is the same containment guarantee
            # _resolve_in_dir used to provide, enforced at the layer the
            # backend itself owns — never spliced raw into SQL.
            backend = get_storage_backend()
            try:
                safe_name = safe_object_name(db_path)
            except ValueError:
                raise ValueError(f"Invalid DuckDB source file name: {db_path}")

            # duckdb_uri() is pure string formatting for every backend (no
            # I/O) -- checked BEFORE backend.exists() so the S3 deferral
            # below is reachable with zero network calls, never a redundant
            # existence probe against a file DuckDB's ATTACH can't read
            # anyway. Reordering this would silently reintroduce a network
            # dependency on the deferred path.
            uri = backend.duckdb_uri(tenant, safe_name)
            if "://" in uri:
                raise ValueError(
                    "DUCKDB source type with an external database file is not "
                    "supported under AURA_STORAGE_BACKEND=s3 (deferred — see "
                    "BUG-035); use a FILE source instead, or run this pipeline "
                    "under AURA_STORAGE_BACKEND=local."
                )
            if not backend.exists(tenant, safe_name):
                raise FileNotFoundError(f"DuckDB source file not found: {os.path.basename(str(db_path))}")
        elif source.table and not source.query:
            # BUG-093: with no connection.database/path, there is nothing to
            # ATTACH -- `source.table` names a table on some external
            # database that was never materialized on this fresh :memory:
            # connection. Returning it here just defers to a confusing
            # generic "Catalog Error" from execute()'s later SELECT. Fail
            # clearly now, same as the missing-table-or-query case below.
            raise ValueError(
                "DuckDB source with only 'table' set has no database to load "
                "it from -- set connection.database (or connection.path) to "
                "the .duckdb file containing that table."
            )
        if not source.query and not source.table:
            raise ValueError("DuckDB source needs table or query")

        attach_alias = f"ext_{_sanitize_id(table_name)}"
        if source.query:
            # A trailing ';' was accepted while the query was spliced into CREATE TABLE AS.
            query = source.query.strip().rstrip(";").rstrip()
            # Defence in depth only: a keyword guard can be talked past, the locked
            # connection below is what keeps the query to this file.
            try:
                _validate_expression(query)
            except ValueError as exc:
                raise ValueError(f"DuckDB source query refused: {exc}") from None
            select = f"SELECT * FROM ({query})"
        else:
            select = f"SELECT * FROM {_q(attach_alias)}.{_q(source.table)}"

        rows_view = f"_aura_duckdb_source_{_sanitize_id(table_name)}"
        side = None
        try:
            side = _locked_source_connection(uri, attach_alias)
            conn.register(rows_view, side.execute(select).to_arrow_reader(10_000))
            try:
                conn.execute(f"CREATE TABLE {_q(table_name)} AS SELECT * FROM {_q(rows_view)}")
            finally:
                conn.unregister(rows_view)
        except duckdb.Error as exc:
            raise _source_error(exc) from exc
        finally:
            if side is not None:
                side.close()
        return table_name

    async def load_join_sources(
        self, conn: Any, steps: Sequence[ProcessingStep], tenant: Optional[str], healer: Any,
    ) -> Dict[str, str]:
        """step.id -> the table that JOIN step's second source was loaded into (BUG-084)."""
        tables: Dict[str, str] = {}
        for step in steps:
            if step.type == StepType.JOIN and step.join_source is not None:
                tables[step.id] = await self._load_source(
                    conn, PipelineSource(**step.join_source.model_dump()), tenant=tenant,
                    table_name=f"join_src_{_sanitize_id(step.id)}",
                )
                if healer is not None:
                    await healer.heal_table(tables[step.id], tables[step.id])
        return tables

    # ── Processing SQL Builder ────────────────────────────────────────

    def _build_processing_sql(
        self,
        conn: Any,
        source_table: str,
        steps: List[ProcessingStep],
        join_tables: Optional[Dict[str, str]] = None,
    ) -> Tuple[str, str, int, int]:
        """Returns (final_table_name, full_sql, steps_executed, steps_skipped)."""
        select, executed, skipped = self.build_select(conn, source_table, steps, join_tables)
        return "pipeline_output", f"CREATE TABLE pipeline_output AS {select}", executed, skipped

    def build_select(
        self,
        conn: Any,
        source_table: str,
        steps: Sequence[ProcessingStep],
        join_tables: Optional[Dict[str, str]] = None,
    ) -> Tuple[str, int, int]:
        """
        Build a CTE chain from processing steps.
        Returns (select_sql, steps_executed, steps_skipped).

        ``join_tables``: step.id -> already-loaded DuckDB table name for that
        JOIN step's ``join_source`` (loaded by ``execute()`` before this is
        called, since loading is async/blocking I/O and this method is not).
        """
        ctes: List[str] = []
        prev = source_table
        skipped = 0
        for step in steps:
            clause = self._step_to_sql(conn, step, prev, join_tables, ctes)
            if clause is None:
                skipped += 1
                continue
            prev = f"step_{len(ctes) + 1}"
            ctes.append(f"{prev} AS (\n  {clause}\n)")
        chain = "WITH " + ",\n".join(ctes) + "\n" if ctes else ""
        return f"{chain}SELECT * FROM {_q(prev)}", len(ctes), skipped

    def _step_to_sql(
        self, conn: Any, step: ProcessingStep, prev: str, join_tables: Optional[Dict[str, str]] = None,
        ctes: Sequence[str] = (),
    ) -> Optional[str]:
        """Convert a processing step to a SQL SELECT clause.

        Returns None only when the step has genuinely nothing to do (a fill-all with no
        NULLs to fill). A step that is missing a required setting, or names an operator,
        type or function outside its allowlist, raises: it used to be skipped -- or, for
        a filter operator, rewritten to '=' -- and the run still reported SUCCESS on
        rows the step never touched (BUG-281).

        ``ctes``: the steps before this one. ``prev`` is a table only for the first step;
        after that it exists nowhere but in the chain being built.
        """
        # BUG-286: a column a step refers to is quoted exactly as named. These references
        # used to go through _sanitize_id, which rewrites every character outside
        # [A-Za-z0-9_] -- so "Order Date" became "Order_Date", a column that does not
        # exist (or, worse, a different column that does). The same holds for a name the
        # caller gives a new column: the next step refers to it as given (BUG-713).
        # _sanitize_id is only for names this method invents.
        cfg = step.config
        t = step.type

        def _bad(reason: str) -> ValueError:
            return ValueError(f"Pipeline step {t.value!r} is misconfigured: {reason}")

        unknown = [k for k in cfg if k not in STEP_SETTINGS.get(t, cfg)]
        if unknown:
            raise _bad(f"unknown setting {unknown[0]!r} (it takes: {', '.join(STEP_SETTINGS[t])})")

        chain = f"WITH {', '.join(ctes)} " if ctes else ""

        def _columns() -> Dict[str, str]:
            return {r[0]: r[1] for r in conn.execute(f"DESCRIBE {chain}SELECT * FROM {_q(prev)}").fetchall()}

        def _named(column: str) -> Dict[str, str]:
            return {c: kind for c, kind in _columns().items() if c.lower() == str(column).lower()}

        def _values(column: str, ordered: bool = False, numbers: bool = False) -> step_values.Values:
            read = step_values.read(conn, chain, prev, _named(column), ordered=ordered)
            values = next(iter(read.values()), step_values.Values(_q(column), ""))
            if values.unclear is not None and (ordered or numbers):
                raise _bad(f"{column!r} is text such as {values.unclear!r}, which does not count as a number or a date. "
                           "Turn it into one in a step before this one")
            return values

        def _argument(function: str, column: str) -> str:
            if column == "*":
                return "*"
            if function == "COUNT" or function in _CALCULATIONS:
                return _values(column, ordered=function != "COUNT").sql
            return _q(column)

        if t == StepType.FILTER:
            condition = str(cfg.get("condition") or "").strip()
            if condition:
                _validate_expression(condition)
                return f"SELECT * FROM {_q(prev)} WHERE {condition}"
            col = cfg.get("column", "")
            op = cfg.get("operator", "=")
            val = cfg.get("value", "")
            if not col:
                raise _bad("no column or condition")
            allowed_ops = {"=", "!=", "<>", ">", "<", ">=", "<=", "LIKE", "NOT LIKE", "IN", "NOT IN", "IS NULL", "IS NOT NULL"}
            if str(op).upper() not in allowed_ops:
                raise _bad(f"unsupported operator {op!r}")
            op = op.upper()
            if op in ("IS NULL", "IS NOT NULL"):
                return f"SELECT * FROM {_q(prev)} WHERE {_values(col).sql} {op}"
            if op in ("LIKE", "NOT LIKE"):
                return f"SELECT * FROM {_q(prev)} WHERE {_q(col)} {op} {quote_literal(val)}"
            items = [val]
            if op in ("IN", "NOT IN"):
                # BUG-475: IN needs a parenthesised list; one quoted scalar was a parser
                # error, so every IN / NOT IN filter (which the generator advertises) failed.
                if isinstance(val, (list, tuple)):
                    items = [str(v) for v in val if v is not None]
                else:
                    items = [v.strip() for v in str(val).split(",") if v.strip()]
                if not items:
                    raise _bad(f"no values for {op}")
            ordered = op in (">", "<", ">=", "<=")
            numbers = all(map(step_values.is_number, items))
            # Whoever looks for the "N/A" itself compares text.
            values = _values(col, ordered, numbers) if ordered or numbers else step_values.Values(_q(col), "")
            if ordered and numbers and values.kind == "VARCHAR" and not step_values.only_codes(
                    conn, chain, prev, col, str(val).strip()):
                raise _bad(f"{col!r} is text, which is neither more nor less than the number {val}. "
                           "Turn it into numbers in a step before this one")
            compared = ", ".join(step_values.literal(v, values.kind) for v in items)
            return f"SELECT * FROM {_q(prev)} WHERE {values.sql} {op} {f'({compared})' if op.endswith('IN') else compared}"

        elif t == StepType.SORT:
            col = cfg.get("column", "")
            direction = cfg.get("direction", "ASC").upper()
            if not col:
                raise _bad("no column")
            if direction not in ("ASC", "DESC"):
                raise _bad(f"unsupported direction {direction!r}")
            return f"SELECT * FROM {_q(prev)} ORDER BY {_values(col, ordered=True).sql} {direction}"

        elif t == StepType.DROP_COLUMNS:
            columns = cfg.get("columns", [])
            excludes = ", ".join(f'{_q(c)}' for c in columns if c)
            if not excludes:
                raise _bad("no columns")
            return f"SELECT * EXCLUDE ({excludes}) FROM {_q(prev)}"

        elif t == StepType.RENAME_COLUMNS:
            mapping = cfg.get("mapping", {})
            renames = ", ".join(f"{_q(old)} AS {_q(new)}" for old, new in mapping.items() if old and new)
            if not renames:
                raise _bad("no column mapping")
            return f"SELECT * RENAME ({renames}) FROM {_q(prev)}"

        elif t == StepType.ADD_COLUMN:
            name = cfg.get("name", "")
            expression = cfg.get("expression", "")
            if not name or not expression:
                raise _bad("name and expression are both required")
            # BUG-082/083: only the output column name was sanitized; the
            # expression itself (free text, reachable via the LLM generator
            # AND the local rule-based parser's own regex) was spliced
            # verbatim, letting it use read_csv_auto/ATTACH/httpfs against
            # the shared, unrestricted DuckDB connection.
            _validate_expression(expression)
            # A second column of the same name would become "amount_1", which no later step refers to.
            if name.lower() in map(str.lower, _columns()):
                return f"SELECT * REPLACE (({expression}) AS {_q(name)}) FROM {_q(prev)}"
            return f"SELECT *, ({expression}) AS {_q(name)} FROM {_q(prev)}"

        elif t == StepType.CAST_TYPE:
            col = cfg.get("column", "")
            new_type = cfg.get("new_type", "")
            if not col or not new_type:
                raise _bad("column and new_type are both required")
            allowed_types = {"INTEGER", "VARCHAR", "DOUBLE", "BOOLEAN", "DATE", "TIMESTAMP", "BIGINT", "FLOAT", "TEXT"}
            if str(new_type).upper() not in allowed_types:
                raise _bad(f"unsupported type {new_type!r} (allowed: {', '.join(sorted(allowed_types))})")
            value, new_type = _q(col), new_type.upper()
            if new_type not in ("VARCHAR", "TEXT"):
                value, kind, _ = _values(col)
                if kind == "VARCHAR":
                    to_number = step_values.NUMBER_TYPE.fullmatch(new_type)
                    text = step_values.castable(conn, chain, prev, col) if to_number else _q(col)
                    value = f"CASE WHEN {step_values.has_no_value(col)} THEN NULL ELSE {text} END"
            return f"SELECT * REPLACE (CAST({value} AS {new_type}) AS {_q(col)}) FROM {_q(prev)}"

        elif t == StepType.FILL_MISSING:
            col = str(cfg.get("column") or "")
            value = "" if cfg.get("fill_value") is None else str(cfg["fill_value"])
            strategy = str(cfg.get("strategy") or "value").strip().lower()
            if not col:
                raise _bad("no column")
            if strategy not in fill_missing.STRATEGIES:
                raise _bad(f"unsupported strategy {strategy!r} (allowed: {', '.join(fill_missing.STRATEGIES)})")
            types = _columns() if col == "*" else _named(col)
            if not types:
                raise _bad(f"there is no column {col!r}")
            columns = step_values.read(conn, chain, prev, types)
            if col == "*":
                # A column without gaps keeps its type, and a table without any is left as it is.
                counts = ", ".join(f"count(*) > count({values.sql})" for values in columns.values())
                # Read to the end: after a PIVOT in the chain, a result left open makes DuckDB
                # refuse the next statement on the locked connection.
                gaps = conn.execute(f"{chain}SELECT {counts} FROM {_q(prev)}").fetchall()[0]
                columns = {c: values for (c, values), gap in zip(columns.items(), gaps) if gap}
            fills = []
            for c, values in columns.items():
                try:
                    fill = fill_missing.fill_value(conn, c, values, strategy, value, named=col != "*")
                except ValueError as exc:
                    raise _bad(str(exc)) from None
                if fill is not None:
                    fills.append(f"COALESCE({values.sql}, {fill}) AS {_q(c)}")
            return f"SELECT * REPLACE ({', '.join(fills)}) FROM {_q(prev)}" if fills else None

        elif t == StepType.DEDUPLICATE:
            columns = cfg.get("columns", [])
            if columns:
                cols = ", ".join(f'{_q(c)}' for c in columns if c)
                return f"SELECT DISTINCT ON ({cols}) * FROM {_q(prev)}"
            return f"SELECT DISTINCT * FROM {_q(prev)}"

        elif t == StepType.AGGREGATE:
            group_by = cfg.get("group_by", [])
            aggregations = cfg.get("aggregations", [])
            if not aggregations:
                raise _bad("no aggregations")
            groups = [_q(c) for c in group_by or [] if c]
            agg_parts = []
            for agg in aggregations:
                func = str(agg.get("function") or "").strip().upper()
                col = agg.get("column") or "*"
                alias = agg.get("alias") or _sanitize_id(f"{func}_{col}")
                if func not in _AGGREGATE_FUNCTIONS:
                    raise _bad(f"unsupported aggregate function {func!r}")
                if col == "*" and func != "COUNT":
                    raise _bad(f"no column for {func}")
                agg_parts.append(f"{func}({_argument(func, col)}) AS {_q(alias)}")
            by = f" GROUP BY {', '.join(groups)}" if groups else ""
            return f"SELECT {', '.join(groups + agg_parts)} FROM {_q(prev)}{by}"

        elif t == StepType.JOIN:
            join_type = cfg.get("join_type", "INNER").upper()
            left_key = cfg.get("left_key", "")
            right_key = cfg.get("right_key", "")
            # BUG-084: `right_table` used to be a bare name from cfg, with
            # no code path anywhere loading that second source into the
            # connection -- every JOIN failed (Catalog Error) or, worse,
            # accidentally matched an internal CTE alias like "step_1".
            # `step.join_source` (models.py) is the real second-source
            # descriptor; execute() loads it before this runs and passes
            # the resulting table name here keyed by step.id.
            right_table = (join_tables or {}).get(step.id)
            if not right_table:
                raise _bad("no join_source to join against")
            if not left_key or not right_key:
                raise _bad("left_key and right_key are both required")
            allowed_joins = {"INNER", "LEFT", "RIGHT", "FULL"}
            if join_type not in allowed_joins:
                raise _bad(f"unsupported join type {join_type!r}")
            return (
                f"SELECT * FROM {_q(prev)} "
                f'{join_type} JOIN {_q(right_table)} '
                f'ON {_q(prev)}.{_q(left_key)} = {_q(right_table)}.{_q(right_key)}'
            )

        elif t == StepType.WINDOW:
            function = cfg.get("function", "ROW_NUMBER").upper()
            col = cfg.get("column", "")
            partition_by = cfg.get("partition_by", [])
            order_by = cfg.get("order_by", "")
            alias = cfg.get("alias") or "window_result"
            if not order_by:
                raise _bad("no order_by")
            if function in ("ROW_NUMBER", "RANK", "DENSE_RANK"):
                argument = ""
            elif function in ("SUM", "AVG", "MIN", "MAX", "LAG", "LEAD", "COUNT"):
                if not col and function != "COUNT":
                    raise _bad(f"no column for {function}")
                argument = _argument(function, col or "*")
            else:
                raise _bad(f"unsupported window function {function!r}")
            partition_clause = ""
            if partition_by:
                pb = ", ".join(f'{_q(c)}' for c in partition_by if c)
                partition_clause = f"PARTITION BY {pb} " if pb else ""
            return (
                f'SELECT *, {function}({argument}) OVER ({partition_clause}ORDER BY {_values(order_by, ordered=True).sql}) '
                f'AS {_q(alias)} FROM {_q(prev)}'
            )

        elif t == StepType.PIVOT:
            values_col = cfg.get("values_column", "")
            pivot_col = cfg.get("pivot_column", "")
            agg_func = str(cfg.get("agg_function", "SUM")).strip().upper()
            # BUG-184: this used to be spliced raw into `USING <agg>(...)`.
            if agg_func not in _AGGREGATE_FUNCTIONS:
                raise _bad(f"unsupported aggregate function {agg_func!r}")
            if not values_col or not pivot_col:
                raise _bad("values_column and pivot_column are both required")
            return (
                f'PIVOT {_q(prev)} ON {_q(pivot_col)} '
                f'USING {agg_func}({_argument(agg_func, values_col)})'
            )

        elif t == StepType.UNPIVOT:
            columns = cfg.get("columns", [])
            cols = ", ".join(f'{_q(c)}' for c in columns if c)
            if not cols:
                raise _bad("no columns")
            return f"UNPIVOT {_q(prev)} ON {cols} INTO NAME variable VALUE value"

        elif t == StepType.LIMIT:
            try:
                n = int(cfg["count"])
            except (KeyError, TypeError, ValueError):
                raise _bad("count must be a whole number") from None
            return f"SELECT * FROM {_q(prev)} LIMIT {n}"

        elif t == StepType.CUSTOM_SQL:
            expression = cfg.get("expression", "").strip()
            if not expression:
                raise _bad("no expression")
            # BUG-082: mirrors etl.py's custom_sql guard (BUG-053) -- this
            # step's expression was never validated at all.
            _validate_expression(expression)
            # Custom SQL must reference {{prev}} as the upstream table
            return expression.replace("{{prev}}", _q(prev))

        # Every StepType above has a branch; reaching here means a step type
        # (e.g. UNION) has no SQL generation implemented yet. Silently
        # returning None here would make the caller skip the step and keep
        # going, producing a wrong result with no error (BUG-010 item 1) —
        # fail the run instead so the caller sees why.
        raise ValueError(f"Pipeline step type {t.value!r} is not implemented")

    # ── Sink Writing ──────────────────────────────────────────────────

    async def _write_sink(
        self, conn: Any, final_table: str, sink: PipelineSink, run: PipelineRun,
        tenant: Optional[str] = None,
    ) -> None:
        """Write the final table to the configured sink."""
        if sink.type == SinkType.FILE:
            # DuckDB COPY over the full final_table is blocking; the
            # deployment runs one uvicorn worker, so offload it (matches
            # the transform SQL execution above).
            await asyncio.to_thread(self._write_file_sink, conn, final_table, sink, run, tenant)
        elif sink.type == SinkType.POSTGRESQL:
            await self._write_pg_sink(conn, final_table, sink, run)
        elif sink.type == SinkType.DUCKDB:
            await asyncio.to_thread(self._write_duckdb_sink, conn, final_table, sink, run, tenant)
        elif sink.type == SinkType.PREVIEW:
            pass  # preview_data already set
        else:
            raise ValueError(f"Unsupported sink type: {sink.type}")

    def _write_file_sink(
        self, conn: Any, final_table: str, sink: PipelineSink, run: PipelineRun,
        tenant: Optional[str] = None,
    ) -> None:
        fmt = (sink.format or "csv").lower()
        base_name = sink.file_name or f"pipeline_output_{run.run_id}"
        # Ensure correct extension
        stem = Path(base_name).stem
        ext_map = {"csv": ".csv", "parquet": ".parquet", "json": ".json"}
        ext = ext_map.get(fmt, ".csv")
        out_name = f"{stem}{ext}"
        # BUG-051: one shared OUTPUT_DIR let any caller download any other
        # tenant's output by guessing/colliding on file_name. Namespace by
        # tenant (same tenant_slug() used for uploaded-source isolation) so
        # GET /pipeline/download/{filename} can only ever resolve inside
        # the requesting caller's own subdirectory.
        tenant_dir = os.path.join(OUTPUT_DIR, tenant_slug(tenant))
        os.makedirs(tenant_dir, exist_ok=True)
        out_path = os.path.join(tenant_dir, out_name)

        # The run's connection is locked down (BUG-276) and cannot COPY to disk, so
        # the result is handed to a fresh connection that runs nothing but this COPY.
        from shared.duckdb_factory import new_connection

        result = conn.execute(f"SELECT * FROM {_q(final_table)}").arrow()
        out = new_connection()
        try:
            out.register("pipeline_output_export", result)
            if fmt == "parquet":
                options = "(FORMAT PARQUET)"
            elif fmt == "json":
                options = "(FORMAT JSON, ARRAY true)"
            else:
                options = "(HEADER, DELIMITER ',')"
            out.execute(f"COPY pipeline_output_export TO {quote_literal(out_path)} {options}")
        finally:
            out.close()

        run.output_file = out_name
        logger.info(f"[Pipeline] Wrote {out_name} ({run.rows_written} rows)")
        if not sink.file_name:
            _prune_auto_named_outputs(tenant_dir)

    async def _write_pg_sink(
        self, conn: Any, final_table: str, sink: PipelineSink, run: PipelineRun
    ) -> None:
        """Write DuckDB table to PostgreSQL."""
        from connectors import ConnectorConfig, PostgreSQLConnector
        from connectors import SourceType as CSourceType

        cfg = sink.connection or {}
        table_name = sink.table or "pipeline_output"
        if sink.if_exists not in ("replace", "append", "fail"):
            raise ValueError(f"Unsupported if_exists for a PostgreSQL sink: {sink.if_exists!r}")

        pg = await open_connector("postgresql", ConnectorConfig(
            source_type=CSourceType.POSTGRESQL,
            name="pipeline_sink",
            host=cfg.get("host"),
            port=cfg.get("port", 5432),
            username=cfg.get("username", "postgres"),
            password=cfg.get("password", ""),
            database=cfg.get("database", "postgres"),
            **tls_settings(cfg),
        ), files_root=None, build=PostgreSQLConnector)

        connected = await pg.connect()
        if not connected:
            raise ConnectionError(f"Cannot connect to PostgreSQL sink. {pg.connect_error}")

        try:
            # Get data from DuckDB (blocking; offload so the event loop stays free)
            # Its own cursor: the DESCRIBE below runs on `conn` and would otherwise
            # replace this pending result before the batches are read.
            result = await asyncio.to_thread(conn.cursor().execute, f"SELECT * FROM {_q(final_table)}")
            col_names = [desc[0] for desc in result.description]

            if not pg.pool:
                raise ConnectionError("PostgreSQL pool not available")

            # Read the DuckDB schema before touching the destination.
            duck_schema = await asyncio.to_thread(
                lambda: conn.execute(f"DESCRIBE {_q(final_table)}").fetchall()
            )

            async with pg.pool.acquire() as pg_conn, pg_conn.transaction():
                # BUG-191: DROP, CREATE and INSERT are one transaction (Postgres DDL is
                # transactional), so a failure part-way rolls back to the previous table
                # instead of leaving it missing or half-loaded.
                if sink.if_exists == "replace":
                    await pg_conn.execute(f"DROP TABLE IF EXISTS {_q(table_name)}")
                pg_type_map = {
                    "INTEGER": "INTEGER", "BIGINT": "BIGINT", "DOUBLE": "DOUBLE PRECISION",
                    "FLOAT": "REAL", "VARCHAR": "TEXT", "BOOLEAN": "BOOLEAN",
                    "DATE": "DATE", "TIMESTAMP": "TIMESTAMP",
                }
                col_defs = []
                for row in duck_schema:
                    duck_type = row[1].upper()
                    pg_type = pg_type_map.get(duck_type, "TEXT")
                    col_defs.append(f'{_q(row[0])} {pg_type}')

                # BUG-285: 'fail' used to share replace's CREATE TABLE IF NOT EXISTS and
                # then insert, so it appended into the table it was meant to protect.
                # A plain CREATE TABLE raises on an existing table before any row is
                # written. 'append' creates the table only when it is missing.
                if_not_exists = "IF NOT EXISTS " if sink.if_exists == "append" else ""
                try:
                    await pg_conn.execute(
                        f"CREATE TABLE {if_not_exists}{_q(table_name)} ({', '.join(col_defs)})"
                    )
                except Exception as exc:
                    if sink.if_exists == "fail" and getattr(exc, "sqlstate", None) == "42P07":
                        raise ValueError(
                            f"Table {table_name!r} already exists and if_exists is 'fail'"
                        ) from exc
                    raise

                # In batches: fetchall() copied the whole result into Python at once.
                placeholders = ", ".join(f"${i+1}" for i in range(len(col_names)))
                insert_sql = f"INSERT INTO {_q(table_name)} VALUES ({placeholders})"
                written = 0
                while True:
                    rows = await asyncio.to_thread(result.fetchmany, _PG_SINK_BATCH_ROWS)
                    if not rows:
                        break
                    await pg_conn.executemany(insert_sql, rows)
                    written += len(rows)

            run.output_table = table_name
            logger.info(f"[Pipeline] Wrote {written} rows to PostgreSQL: {table_name}")

        finally:
            await pg.disconnect()

    def _write_duckdb_sink(
        self, conn: Any, final_table: str, sink: PipelineSink, run: PipelineRun,
        tenant: Optional[str] = None,
    ) -> None:
        # BUG-279: this used to CREATE TABLE on `conn` -- the run's own in-memory
        # connection, closed as soon as execute() returns -- so the run reported
        # success with output_table set and nothing was kept. The table now goes
        # into the tenant's own database file, next to its file-sink outputs, where
        # GET /pipeline/download/{output_file} serves it.
        from shared.duckdb_factory import new_connection

        table_name = sink.table or "pipeline_output_saved"
        if sink.if_exists not in ("replace", "append", "fail"):
            raise ValueError(f"Unsupported if_exists for a DuckDB sink: {sink.if_exists!r}")
        tenant_dir = os.path.join(OUTPUT_DIR, tenant_slug(tenant))
        os.makedirs(tenant_dir, exist_ok=True)
        db_path = os.path.join(tenant_dir, DUCKDB_SINK_FILE)

        result = conn.execute(f"SELECT * FROM {_q(final_table)}").arrow()
        with _duckdb_sink_lock:
            out = new_connection(db_path)
            try:
                out.register("pipeline_output_export", result)
                exists = out.execute(
                    "SELECT 1 FROM information_schema.tables "
                    "WHERE table_schema = 'main' AND table_name = ?", [table_name],
                ).fetchone() is not None
                if exists and sink.if_exists == "fail":
                    raise ValueError(f"Table {table_name!r} already exists and if_exists is 'fail'")
                if exists and sink.if_exists == "append":
                    out.execute(f"INSERT INTO {_q(table_name)} BY NAME SELECT * FROM pipeline_output_export")
                else:
                    out.execute(
                        f"CREATE OR REPLACE TABLE {_q(table_name)} AS SELECT * FROM pipeline_output_export")
            finally:
                out.close()

        run.output_table = table_name
        run.output_file = DUCKDB_SINK_FILE
        logger.info(f"[Pipeline] Wrote to DuckDB table: {table_name}")
