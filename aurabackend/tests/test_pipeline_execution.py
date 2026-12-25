"""
Pipeline Execution Tests
========================
Hermetic, no-network tests that a pipeline run actually reads data.

Three live bugs made every pipeline run return status "failed" /
rows_read 0 with HTTP 200:

1. FILE sources: the engine resolved uploads against a hardcoded,
   import-time constant that ignored AURA_UPLOADS_ROOT and the
   per-tenant upload subfolder the rest of the app writes to.
2. DUCKDB sources: the engine only ever opened an empty ":memory:"
   connection and never ATTACHed the external .duckdb file named in
   source.connection["database"], so any table reference raised
   "Catalog Error: Table with name X does not exist!" even though the
   table exists on disk.
3. (BUG-035) Both source types read the local filesystem directly
   instead of going through the active shared.storage StorageBackend,
   so a file uploaded under AURA_STORAGE_BACKEND=s3 was unreachable —
   see aurabackend/tests/test_pipeline_storage_backend.py and
   test_storage_s3_duckdb.py for the router-level, real-S3-backed proof.

The tests below exercise PipelineEngine.execute(..., tenant=...) — the
StorageBackend-routed public contract the router (pipelines.py) calls
through — writing their fixture files via get_storage_backend().write()
under an isolated AURA_UPLOADS_ROOT (local mode), exactly as a real
upload would.
"""
from __future__ import annotations

import duckdb
import pytest

from pipeline.engine import PipelineEngine
from pipeline.generator import PipelineGenerator
from pipeline.models import (
    JoinSource,
    Pipeline,
    PipelineSink,
    PipelineSource,
    PipelineStatus,
    ProcessingStep,
    SinkType,
    SourceType,
    StepType,
)


def _isolate_storage(tmp_path, monkeypatch):
    """Point the storage backend at an isolated, per-test root (local mode)."""
    monkeypatch.setenv("AURA_UPLOADS_ROOT", str(tmp_path))
    monkeypatch.delenv("AURA_STORAGE_BACKEND", raising=False)
    from shared.storage import reset_storage_backend
    reset_storage_backend()


@pytest.mark.asyncio
async def test_file_source_reads_real_csv_through_storage_backend(tmp_path, monkeypatch):
    """A FILE source resolves through the active StorageBackend (BUG-035),
    scoped by tenant rather than a flat/hardcoded local path, and reports
    the real row count + values."""
    _isolate_storage(tmp_path, monkeypatch)
    from shared.storage import get_storage_backend
    tenant = "tenant_abc123"
    get_storage_backend().write(
        tenant, "customers.csv",
        b"id,name,revenue\n1,Alice,100\n2,Bob,250\n3,Carol,75\n",
    )

    pipeline = Pipeline(
        name="file-source-test",
        source=PipelineSource(type=SourceType.FILE, file_name="customers.csv"),
        sink=PipelineSink(type=SinkType.PREVIEW),
    )

    engine = PipelineEngine()
    run = await engine.execute(pipeline, preview_only=True, tenant=tenant)

    assert run.status == PipelineStatus.SUCCESS, run.error
    assert run.rows_read == 3
    assert run.columns_in == ["id", "name", "revenue"]
    names = {row["name"] for row in run.preview_data}
    assert names == {"Alice", "Bob", "Carol"}


@pytest.mark.asyncio
async def test_duckdb_source_reads_real_external_db_table(tmp_path, monkeypatch):
    """A DUCKDB source with connection.database names an external .duckdb
    file; the engine must ATTACH it (not just query an empty :memory:), read
    through the active StorageBackend (BUG-035)."""
    _isolate_storage(tmp_path, monkeypatch)
    from shared.storage import get_storage_backend
    tenant = "tenant_abc123"

    # Build the .duckdb file on a scratch path, then write its bytes through
    # the backend exactly as a real upload would.
    scratch_db = tmp_path / "scratch_warehouse.duckdb"
    con = duckdb.connect(str(scratch_db))
    con.execute("CREATE TABLE regions (id INTEGER, name VARCHAR, population BIGINT)")
    con.executemany(
        "INSERT INTO regions VALUES (?, ?, ?)",
        [(1, "North", 1000), (2, "South", 2000), (3, "East", 1500)],
    )
    con.close()
    get_storage_backend().write(tenant, "warehouse.duckdb", scratch_db.read_bytes())

    pipeline = Pipeline(
        name="duckdb-source-test",
        source=PipelineSource(
            type=SourceType.DUCKDB,
            table="regions",
            connection={"database": "warehouse.duckdb"},
        ),
        sink=PipelineSink(type=SinkType.PREVIEW),
    )

    engine = PipelineEngine()
    run = await engine.execute(pipeline, preview_only=True, tenant=tenant)

    assert run.status == PipelineStatus.SUCCESS, run.error
    assert run.rows_read == 3
    populations = {row["population"] for row in run.preview_data}
    assert populations == {1000, 2000, 1500}


@pytest.mark.asyncio
async def test_duckdb_source_missing_file_reports_failed_run(tmp_path, monkeypatch):
    """A DUCKDB source naming a .duckdb file that was never uploaded must
    fail the run with a clear FileNotFoundError message (local mode), not
    raise an unhandled exception."""
    _isolate_storage(tmp_path, monkeypatch)

    pipeline = Pipeline(
        name="duckdb-source-missing-test",
        source=PipelineSource(
            type=SourceType.DUCKDB,
            table="regions",
            connection={"database": "does_not_exist.duckdb"},
        ),
        sink=PipelineSink(type=SinkType.PREVIEW),
    )

    engine = PipelineEngine()
    run = await engine.execute(pipeline, preview_only=True, tenant="tenant_abc123")

    assert run.status == PipelineStatus.FAILED
    assert "not found" in run.error.lower()


@pytest.mark.asyncio
async def test_duckdb_source_with_only_table_set_fails_clearly(tmp_path, monkeypatch):
    # BUG-093: a DUCKDB source with only `table` set (no connection.database
    # or connection.path) has nothing to ATTACH -- source.table names a
    # table on some external database that was never materialized on the
    # fresh :memory: connection. Previously this returned the bare table
    # name unchecked, and execute()'s later SELECT failed with a generic,
    # misleading DuckDB Catalog Error instead of a clear validation message.
    _isolate_storage(tmp_path, monkeypatch)

    pipeline = Pipeline(
        name="duckdb-source-table-only-test",
        source=PipelineSource(type=SourceType.DUCKDB, table="regions"),
        sink=PipelineSink(type=SinkType.PREVIEW),
    )

    engine = PipelineEngine()
    run = await engine.execute(pipeline, preview_only=True, tenant="tenant_abc123")

    assert run.status == PipelineStatus.FAILED
    assert "catalog error" not in run.error.lower()
    assert "no database to load it from" in run.error.lower()


def test_duckdb_source_s3_deferral_raises_before_any_network_call(monkeypatch):
    """BUG-035 fix #2: the DUCKDB source's db_path branch must check the
    resolved URI for '://' (pure string formatting, no I/O for any backend)
    BEFORE calling backend.exists() — otherwise the S3-deferral path would
    make a network call it has no need to make. Point the S3 endpoint at a
    port nothing listens on: if the ordering regressed and exists() ran
    first, this would raise a connection error instead of the intended
    ValueError, failing the test either way."""
    monkeypatch.setenv("AURA_STORAGE_BACKEND", "s3")
    monkeypatch.setenv("AURA_S3_BUCKET", "aura-test")
    monkeypatch.setenv("AURA_S3_ENDPOINT_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("AURA_S3_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AURA_S3_SECRET_ACCESS_KEY", "test")
    from shared.config import reload_settings
    reload_settings()
    from shared.storage import reset_storage_backend
    reset_storage_backend()

    from pipeline.models import PipelineSource

    source = PipelineSource(
        type=SourceType.DUCKDB,
        table="regions",
        connection={"database": "warehouse.duckdb"},
    )

    engine = PipelineEngine()
    con = duckdb.connect(":memory:")
    try:
        with pytest.raises(ValueError, match="deferred"):
            engine._load_duckdb_source(con, source, tenant="acme")
    finally:
        con.close()
        reset_storage_backend()


@pytest.mark.asyncio
async def test_union_step_fails_run_instead_of_silently_skipping(tmp_path, monkeypatch):
    """StepType.UNION has no SQL-generation branch in _step_to_sql. Before
    this fix it fell through to `return None`, which the caller treats as
    "skip" — the run reported SUCCESS with the union step silently dropped,
    a wrong result with no error (BUG-010 item 1). It must now fail the run
    with a clear message instead."""
    _isolate_storage(tmp_path, monkeypatch)
    from shared.storage import get_storage_backend
    tenant = "tenant_abc123"
    get_storage_backend().write(tenant, "customers.csv", b"id,name\n1,Alice\n2,Bob\n")

    pipeline = Pipeline(
        name="union-step-test",
        source=PipelineSource(type=SourceType.FILE, file_name="customers.csv"),
        steps=[ProcessingStep(type=StepType.UNION, config={})],
        sink=PipelineSink(type=SinkType.PREVIEW),
    )

    engine = PipelineEngine()
    run = await engine.execute(pipeline, preview_only=True, tenant=tenant)

    assert run.status == PipelineStatus.FAILED
    assert "union" in run.error.lower()


@pytest.mark.asyncio
async def test_add_column_step_rejects_file_read_expression(tmp_path, monkeypatch):
    """BUG-082/083: ADD_COLUMN's expression was spliced verbatim into the
    generated SQL with only the output column name sanitized -- the
    expression itself could use read_csv_auto/ATTACH/httpfs against the
    shared, unrestricted DuckDB connection to read arbitrary files or other
    tenants' data. Must now fail the run instead of executing it."""
    _isolate_storage(tmp_path, monkeypatch)
    from shared.storage import get_storage_backend
    tenant = "tenant_abc123"
    get_storage_backend().write(tenant, "customers.csv", b"id,name\n1,Alice\n2,Bob\n")

    pipeline = Pipeline(
        name="add-column-injection-test",
        source=PipelineSource(type=SourceType.FILE, file_name="customers.csv"),
        steps=[ProcessingStep(type=StepType.ADD_COLUMN, config={
            "name": "leaked",
            "expression": "(SELECT data FROM read_csv_auto('/etc/passwd'))",
        })],
        sink=PipelineSink(type=SinkType.PREVIEW),
    )

    engine = PipelineEngine()
    run = await engine.execute(pipeline, preview_only=True, tenant=tenant)

    assert run.status == PipelineStatus.FAILED
    # Must be OUR validator's message, not DuckDB's own runtime error --
    # on a machine where /etc/passwd doesn't exist, DuckDB fails with its
    # own "No files found" IO error, which echoes the failing query text
    # (including "read_csv") -- a looser substring check would pass
    # vacuously whether or not the guard ever fired.
    assert "may not call file/network" in run.error  # BUG-599: AST guard message


@pytest.mark.asyncio
async def test_custom_sql_step_rejects_attach_expression(tmp_path, monkeypatch):
    """BUG-082: CUSTOM_SQL's expression had no validation at all (unlike
    api_gateway/routers/etl.py's custom_sql handler, fixed for the same
    vulnerability class in BUG-053)."""
    _isolate_storage(tmp_path, monkeypatch)
    from shared.storage import get_storage_backend
    tenant = "tenant_abc123"
    get_storage_backend().write(tenant, "customers.csv", b"id,name\n1,Alice\n2,Bob\n")

    pipeline = Pipeline(
        name="custom-sql-injection-test",
        source=PipelineSource(type=SourceType.FILE, file_name="customers.csv"),
        steps=[ProcessingStep(type=StepType.CUSTOM_SQL, config={
            # CUSTOM_SQL's expression becomes the CTE's entire body (not an
            # embedded sub-expression), so a syntactically valid, standalone
            # query -- not semicolon-stacking, which DuckDB's parser rejects
            # regardless -- is the realistic exploit shape here.
            "expression": "SELECT * FROM read_csv_auto('/etc/passwd')",
        })],
        sink=PipelineSink(type=SinkType.PREVIEW),
    )

    engine = PipelineEngine()
    run = await engine.execute(pipeline, preview_only=True, tenant=tenant)

    assert run.status == PipelineStatus.FAILED
    assert "may not call file/network" in run.error  # BUG-599: AST guard message


@pytest.mark.asyncio
async def test_join_step_actually_loads_and_joins_the_second_source(tmp_path, monkeypatch):
    """BUG-084: JOIN steps referenced step.config['right_table'] as a bare
    table name, but no code path ever loaded step.join_source (the real
    second-source descriptor) into the connection -- every JOIN pipeline
    failed with a Catalog Error (or, worse, silently matched an internal
    CTE alias like "step_1" if right_table happened to collide with one).
    Prove a real two-file join actually executes and produces the correct
    joined row."""
    _isolate_storage(tmp_path, monkeypatch)
    from shared.storage import get_storage_backend
    tenant = "tenant_abc123"
    get_storage_backend().write(tenant, "orders.csv", b"order_id,customer_id,amount\n1,100,50\n2,200,75\n")
    get_storage_backend().write(tenant, "customers.csv", b"customer_id,name\n100,Alice\n200,Bob\n")

    pipeline = Pipeline(
        name="join-test",
        source=PipelineSource(type=SourceType.FILE, file_name="orders.csv"),
        steps=[ProcessingStep(
            type=StepType.JOIN,
            config={"join_type": "INNER", "left_key": "customer_id", "right_key": "customer_id"},
            join_source=JoinSource(type=SourceType.FILE, file_name="customers.csv"),
        )],
        sink=PipelineSink(type=SinkType.PREVIEW),
    )

    engine = PipelineEngine()
    run = await engine.execute(pipeline, preview_only=True, tenant=tenant)

    assert run.status == PipelineStatus.SUCCESS, run.error
    assert run.rows_written == 2
    assert "name" in run.columns_out
    names = {row["name"] for row in run.preview_data}
    assert names == {"Alice", "Bob"}


def _generator() -> PipelineGenerator:
    # get_file_schema() touches no LLM/parser state — skip __init__ so
    # this stays hermetic (no LLM provider setup required for the test).
    return PipelineGenerator.__new__(PipelineGenerator)


def test_get_file_schema_reads_real_csv_through_storage_backend(tmp_path, monkeypatch):
    """generator.get_file_schema() must resolve through the active
    StorageBackend (BUG-035), scoped by tenant rather than a hardcoded/flat
    local directory, and report the file's real columns."""
    _isolate_storage(tmp_path, monkeypatch)
    from shared.storage import get_storage_backend
    tenant = "tenant_abc123"
    get_storage_backend().write(
        tenant, "customers.csv",
        b"id,name,revenue\n1,Alice,100\n2,Bob,250\n3,Carol,75\n",
    )

    schema = _generator().get_file_schema("customers.csv", tenant=tenant)

    assert "error" not in schema, schema
    assert [c["name"] for c in schema["columns"]] == ["id", "name", "revenue"]
    assert schema["row_count"] == 3


@pytest.mark.asyncio
async def test_pg_sink_quotes_table_name_containing_double_quote(monkeypatch):
    monkeypatch.setenv("AURA_CONNECTORS_ALLOW_PRIVATE_HOSTS", "true")  # local fake (BUG-404)
    """BUG-020 #1: sink.table is raw pipeline-definition input; it must be
    quoted via quote_identifier before splicing into DROP/CREATE/INSERT,
    not spliced in raw where a `"` could break out of the identifier."""
    import connectors
    from pipeline.engine import PipelineEngine
    from pipeline.models import PipelineRun, PipelineSink, PipelineStatus, SinkType

    executed_sql: list = []

    class FakePgConn:
        async def execute(self, sql, *args):
            executed_sql.append(sql)

        async def executemany(self, sql, rows):
            executed_sql.append(sql)

        def transaction(self):
            # The sink now wraps DROP/CREATE/INSERT in a transaction (BUG-191).
            class _Tx:
                async def __aenter__(self_inner):
                    return self_inner

                async def __aexit__(self_inner, *exc):
                    return False

            return _Tx()

    class FakeAcquireCtx:
        async def __aenter__(self):
            return FakePgConn()

        async def __aexit__(self, *exc):
            return False

    class FakePool:
        def acquire(self):
            return FakeAcquireCtx()

    class FakePostgreSQLConnector:
        def __init__(self, config):
            self.pool = FakePool()

        async def connect(self):
            return True

        async def disconnect(self):
            return True

    monkeypatch.setattr(connectors, "PostgreSQLConnector", FakePostgreSQLConnector)

    import pipeline.engine as engine_module

    real_to_thread = engine_module.asyncio.to_thread
    offloaded_funcs: list = []

    async def spy_to_thread(func, *args, **kwargs):
        offloaded_funcs.append(getattr(func, "__name__", func))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(engine_module.asyncio, "to_thread", spy_to_thread)

    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE pipeline_output (id INTEGER)")
    con.execute("INSERT INTO pipeline_output VALUES (1), (2)")

    evil_table = 'evil"; DROP TABLE users; --'
    sink = PipelineSink(type=SinkType.POSTGRESQL, table=evil_table, if_exists="replace")
    run = PipelineRun(pipeline_id="p1", status=PipelineStatus.RUNNING)

    engine = PipelineEngine()
    await engine._write_pg_sink(con, "pipeline_output", sink, run)

    # The identifier must be quoted with embedded `"` doubled — never
    # spliced raw where it could terminate the identifier early.
    expected_quoted = '"' + evil_table.replace('"', '""') + '"'
    assert any(expected_quoted in sql for sql in executed_sql), executed_sql
    assert not any(f"DROP TABLE IF EXISTS {evil_table}" in sql for sql in executed_sql)
    assert not any(f"INSERT INTO {evil_table}" in sql for sql in executed_sql)

    # BUG: the full-table SELECT/DESCRIBE + fetchall() against DuckDB are
    # synchronous and must not run inline on the event loop (backend.md
    # Async safety) — they must be dispatched via asyncio.to_thread.
    assert "execute" in offloaded_funcs, (
        f"_write_pg_sink's DuckDB SELECT/DESCRIBE must run via asyncio.to_thread, "
        f"not inline on the event loop. Offloaded calls seen: {offloaded_funcs}"
    )
    assert "fetchmany" in offloaded_funcs, (
        f"_write_pg_sink's DuckDB fetchmany() must run via asyncio.to_thread, "
        f"not inline on the event loop. Offloaded calls seen: {offloaded_funcs}"
    )


@pytest.mark.uasr_unreachable  # no UASR in this test: sources pass the heal step unhealed (tests/conftest.py)
@pytest.mark.asyncio
async def test_file_sink_write_offloaded_to_thread(tmp_path, monkeypatch):
    """_write_sink's FILE branch calls the synchronous _write_file_sink,
    which runs a blocking DuckDB `COPY ... TO ...` over the full result
    table. Under this repo's single-uvicorn-worker deployment, calling it
    inline would freeze every concurrent tenant's request for its duration.
    It must be dispatched via asyncio.to_thread, matching the transform SQL
    execution earlier in execute()."""
    import pipeline.engine as engine_module

    _isolate_storage(tmp_path, monkeypatch)
    from shared.storage import get_storage_backend
    tenant = "tenant_abc123"
    get_storage_backend().write(tenant, "customers.csv", b"id,name\n1,Alice\n2,Bob\n")

    real_to_thread = engine_module.asyncio.to_thread
    offloaded_funcs: list = []

    async def spy_to_thread(func, *args, **kwargs):
        offloaded_funcs.append(getattr(func, "__name__", func))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(engine_module.asyncio, "to_thread", spy_to_thread)
    monkeypatch.setattr(engine_module, "OUTPUT_DIR", str(tmp_path))

    pipeline = Pipeline(
        name="file-sink-offload-test",
        source=PipelineSource(type=SourceType.FILE, file_name="customers.csv"),
        sink=PipelineSink(type=SinkType.FILE, format="csv", file_name="out.csv"),
    )

    engine = PipelineEngine()
    run = await engine.execute(pipeline, preview_only=False, tenant=tenant)

    assert run.status == PipelineStatus.SUCCESS, run.error
    assert "_write_file_sink" in offloaded_funcs, (
        f"_write_file_sink must run via asyncio.to_thread, not inline on the "
        f"event loop (see backend.md Async safety). Offloaded calls seen: "
        f"{offloaded_funcs}"
    )


@pytest.mark.uasr_unreachable  # no UASR in this test: sources pass the heal step unhealed (tests/conftest.py)
@pytest.mark.asyncio
async def test_file_sink_output_is_namespaced_per_tenant(tmp_path, monkeypatch):
    """BUG-051: two tenants running pipelines with the SAME sink file_name
    must land in separate, tenant-scoped subdirectories -- not collide in
    one shared OUTPUT_DIR, which is what let any caller read another
    tenant's pipeline output via GET /pipeline/download/{filename}."""
    import os

    import pipeline.engine as engine_module

    _isolate_storage(tmp_path, monkeypatch)
    from shared.storage import get_storage_backend
    get_storage_backend().write("tenant_a", "customers.csv", b"id,name\n1,Alice\n")
    get_storage_backend().write("tenant_b", "customers.csv", b"id,name\n2,Bob\n")
    monkeypatch.setattr(engine_module, "OUTPUT_DIR", str(tmp_path))

    def _pipeline():
        return Pipeline(
            name="tenant-isolation-test",
            source=PipelineSource(type=SourceType.FILE, file_name="customers.csv"),
            sink=PipelineSink(type=SinkType.FILE, format="csv", file_name="export.csv"),
        )

    engine = PipelineEngine()
    run_a = await engine.execute(_pipeline(), preview_only=False, tenant="tenant_a")
    run_b = await engine.execute(_pipeline(), preview_only=False, tenant="tenant_b")

    assert run_a.status == PipelineStatus.SUCCESS, run_a.error
    assert run_b.status == PipelineStatus.SUCCESS, run_b.error

    path_a = os.path.join(str(tmp_path), "tenant_a", "export.csv")
    path_b = os.path.join(str(tmp_path), "tenant_b", "export.csv")
    assert os.path.exists(path_a), "tenant_a's output must live under its own subdirectory"
    assert os.path.exists(path_b), "tenant_b's output must live under its own subdirectory"
    with open(path_a) as f:
        assert "Alice" in f.read()
    with open(path_b) as f:
        assert "Bob" in f.read()
    # Neither tenant's data leaked into a flat, shared top-level file.
    assert not os.path.exists(os.path.join(str(tmp_path), "export.csv"))


@pytest.mark.uasr_unreachable  # no UASR in this test: sources pass the heal step unhealed (tests/conftest.py)
@pytest.mark.asyncio
async def test_duckdb_sink_write_offloaded_to_thread(tmp_path, monkeypatch):
    """_write_sink's DUCKDB branch calls the synchronous _write_duckdb_sink,
    which runs a blocking `CREATE TABLE ... AS SELECT * FROM ...` over the
    full result table. It must be dispatched via asyncio.to_thread for the
    same reason as the FILE sink above."""
    import pipeline.engine as engine_module

    _isolate_storage(tmp_path, monkeypatch)
    from shared.storage import get_storage_backend
    tenant = "tenant_abc123"
    get_storage_backend().write(tenant, "customers.csv", b"id,name\n1,Alice\n2,Bob\n")

    real_to_thread = engine_module.asyncio.to_thread
    offloaded_funcs: list = []

    async def spy_to_thread(func, *args, **kwargs):
        offloaded_funcs.append(getattr(func, "__name__", func))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(engine_module.asyncio, "to_thread", spy_to_thread)

    pipeline = Pipeline(
        name="duckdb-sink-offload-test",
        source=PipelineSource(type=SourceType.FILE, file_name="customers.csv"),
        sink=PipelineSink(type=SinkType.DUCKDB, table="pipeline_output_saved", if_exists="replace"),
    )

    engine = PipelineEngine()
    run = await engine.execute(pipeline, preview_only=False, tenant=tenant)

    assert run.status == PipelineStatus.SUCCESS, run.error
    assert "_write_duckdb_sink" in offloaded_funcs, (
        f"_write_duckdb_sink must run via asyncio.to_thread, not inline on the "
        f"event loop (see backend.md Async safety). Offloaded calls seen: "
        f"{offloaded_funcs}"
    )


@pytest.mark.asyncio
async def test_kafka_source_create_and_insert_offloaded_to_thread(monkeypatch):
    """_load_kafka_source's CREATE TABLE + per-row INSERT loop over every
    consumed Kafka message is synchronous DuckDB work, same shape as
    _load_db_source's _create_and_insert. It must run via asyncio.to_thread,
    not inline on the event loop (single-uvicorn-worker constraint, see
    backend.md Async safety) -- otherwise a large batch freezes every
    concurrent tenant's request for the whole insert loop."""
    import pipeline.engine as engine_module
    from shared.duckdb_factory import new_connection

    async def _fake_consume_batch(cfg, progress_cb=None):
        return [
            {"id": "1", "event": "click"},
            {"id": "2", "event": "view"},
            {"id": "3", "event": "click"},
        ]

    import shared.kafka_client as kafka_client_module
    monkeypatch.setattr(kafka_client_module, "consume_batch", _fake_consume_batch)

    real_to_thread = engine_module.asyncio.to_thread
    offloaded_funcs: list = []

    async def spy_to_thread(func, *args, **kwargs):
        offloaded_funcs.append(getattr(func, "__name__", func))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(engine_module.asyncio, "to_thread", spy_to_thread)

    source = PipelineSource(
        type=SourceType.KAFKA,
        connection={"topic": "events", "bootstrap_servers": "localhost:9092"},
    )

    conn = new_connection()
    try:
        engine = PipelineEngine()
        table_name = await engine._load_kafka_source(conn, source)

        assert table_name == "source_data"
        assert conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0] == 3
        assert "_create_and_insert" in offloaded_funcs, (
            f"_load_kafka_source's CREATE TABLE + per-row INSERT loop must run "
            f"via asyncio.to_thread, not inline on the event loop (see "
            f"backend.md Async safety). Offloaded calls seen: {offloaded_funcs}"
        )
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_kafka_source_insert_is_batched_not_per_row(monkeypatch):
    """DSR-001 regression: _load_kafka_source's insert used a per-row
    conn.execute() loop (one round-trip per message), violating this repo's
    documented bulk-write performance rule. It must use conn.executemany()
    -- a single call carrying all rows -- instead."""

    async def _fake_consume_batch(cfg, progress_cb=None):
        return [{"id": str(i), "event": "click"} for i in range(50)]

    import shared.kafka_client as kafka_client_module
    monkeypatch.setattr(kafka_client_module, "consume_batch", _fake_consume_batch)

    execute_calls: list = []
    executemany_calls: list = []

    class SpyConn:
        def __init__(self, real):
            self._real = real

        def execute(self, sql, *args, **kwargs):
            execute_calls.append(sql)
            return self._real.execute(sql, *args, **kwargs)

        def executemany(self, sql, params):
            executemany_calls.append((sql, params))
            return self._real.executemany(sql, params)

        def __getattr__(self, name):
            return getattr(self._real, name)

    from shared.duckdb_factory import new_connection
    real_conn = new_connection()
    spy_conn = SpyConn(real_conn)
    try:
        source = PipelineSource(
            type=SourceType.KAFKA,
            connection={"topic": "events", "bootstrap_servers": "localhost:9092"},
        )
        engine = PipelineEngine()
        table_name = await engine._load_kafka_source(spy_conn, source)

        assert real_conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0] == 50
        # Since BUG-280 the rows arrive as one Arrow table read by a single
        # CREATE TABLE ... AS, so there is no insert statement at all.
        assert len(execute_calls) == 1, (
            f"expected exactly 1 execute() call (CREATE TABLE AS over all rows), got "
            f"{len(execute_calls)}: {execute_calls}"
        )
        assert executemany_calls == []
    finally:
        real_conn.close()


@pytest.mark.asyncio
async def test_db_source_insert_is_batched_not_per_row(monkeypatch):
    monkeypatch.setenv("AURA_CONNECTORS_ALLOW_PRIVATE_HOSTS", "true")  # local fake (BUG-404)
    """DSR-001 regression: _load_db_source's insert used the same per-row
    conn.execute() loop as _load_kafka_source. Must use executemany()."""
    import connectors
    from shared.sql_identifiers import quote_identifier

    class FakePostgreSQLConnector:
        def __init__(self, config):
            pass

        async def connect(self):
            return True

        async def disconnect(self):
            return True

        async def table_reference(self, table_name):
            return quote_identifier(table_name)

        async def execute_query(self, query, limit=None, raise_errors=False):
            return [{"id": str(i), "amount": str(i * 10)} for i in range(50)]

    monkeypatch.setattr(connectors, "PostgreSQLConnector", FakePostgreSQLConnector)

    execute_calls: list = []
    executemany_calls: list = []

    class SpyConn:
        def __init__(self, real):
            self._real = real

        def execute(self, sql, *args, **kwargs):
            execute_calls.append(sql)
            return self._real.execute(sql, *args, **kwargs)

        def executemany(self, sql, params):
            executemany_calls.append((sql, params))
            return self._real.executemany(sql, params)

        def __getattr__(self, name):
            return getattr(self._real, name)

    from shared.duckdb_factory import new_connection
    real_conn = new_connection()
    spy_conn = SpyConn(real_conn)
    try:
        source = PipelineSource(
            type=SourceType.POSTGRESQL,
            connection={"host": "localhost", "database": "test"},
            table="orders",
        )
        engine = PipelineEngine()
        table_name = await engine._load_db_source(spy_conn, source)

        assert real_conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0] == 50
        # Since BUG-280 the rows arrive as one Arrow table read by a single
        # CREATE TABLE ... AS, so there is no insert statement at all.
        assert len(execute_calls) == 1, (
            f"expected exactly 1 execute() call (CREATE TABLE AS over all rows), got "
            f"{len(execute_calls)}: {execute_calls}"
        )
        assert executemany_calls == []
    finally:
        real_conn.close()


def test_get_file_schema_rejects_path_traversal(tmp_path, monkeypatch):
    """A traversal file_name must never escape the tenant's storage
    namespace to read an unrelated file elsewhere on disk (e.g. a signing
    key). safe_object_name() rejects any separator outright (BUG-035),
    before the name ever reaches a path join."""
    _isolate_storage(tmp_path, monkeypatch)
    secret_dir = tmp_path / "keys"
    secret_dir.mkdir()
    (secret_dir / "signing_ed25519.pem").write_text(
        "-----BEGIN PRIVATE KEY-----\nSECRET\n-----END PRIVATE KEY-----\n", encoding="utf-8"
    )

    gen = _generator()
    for evil in ("../keys/signing_ed25519.pem", "../../etc/passwd", "/etc/passwd"):
        schema = gen.get_file_schema(evil, tenant="tenant_abc123")
        assert "error" in schema, f"traversal not rejected for {evil!r}: {schema}"
