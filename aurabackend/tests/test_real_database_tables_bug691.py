"""A customer's own tables: the column types and names that PostgreSQL and MySQL really have (BUG-691 to BUG-697).

Tier B: real servers (AURA_PG_TEST_DSN, AURA_MYSQL_TEST_DSN). CI's PostgreSQL lane has both."""
from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from decimal import Decimal

import duckdb
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import metadata_store.db as metadata_db
from api_gateway import persistence
from api_gateway.routers import connections, queries
from pipeline.engine import PipelineEngine
from pipeline.models import PipelineSource, SourceType
from shared.middleware import register_exception_handlers
from shared.sql_identifiers import quote_identifier, quote_mysql_identifier
from shared.storage import get_storage_backend, reset_storage_backend
from tests.test_source_query_only_reads_bug687 import _as_owner, _login
from uasr import service
from uasr.db import init_uasr_db
from uasr.drift_detector import DriftDetector

KINDS = pytest.mark.parametrize("kind", ["postgresql", "mysql"])
TABLE = "Order Items"
QUOTE = {"postgresql": quote_identifier, "mysql": quote_mysql_identifier}

COLUMNS = {
    "postgresql": """id int, big bigint, amount numeric(12,2), day date, placed timestamp, at timestamptz, clock time,
        took interval, uid uuid, raw bytea, meta jsonb, tags text[], ip inet, ratio float8, ok boolean""",
    "mysql": """id int, big bigint, amount decimal(12,2), day date, placed datetime, took time, raw blob, meta json,
        flags bit(3), wide bigint unsigned, ratio double, kind enum('a','b')""",
}
ROW = {
    "postgresql": """1, 1234567890123456789, 12.50, '2026-01-02', '2026-01-02 03:04:05', '2026-01-02 03:04:05+02', '01:02:03',
        '-1 hour', '11111111-2222-3333-4444-555555555555', '\\x00ff', '{"a": [1, 2]}', '{x,y}', '10.0.0.1', 0.1, true""",
    "mysql": """1, 1234567890123456789, 12.50, '2026-01-02', '2026-01-02 03:04:05', '-01:00:00', x'00ff',
        '{"a": [1, 2]}', b'101', 18446744073709551615, 0.1, 'a'""",
}
SHARED = {"id": 1, "big": 1234567890123456789, "amount": Decimal("12.50"), "day": dt.date(2026, 1, 2),
          "placed": dt.datetime(2026, 1, 2, 3, 4, 5), "took": "-01:00:00", "raw": b"\x00\xff", "meta": '{"a": [1, 2]}',
          "ratio": 0.1}
COPIED = {
    "postgresql": {**SHARED, "at": dt.datetime(2026, 1, 2, 1, 4, 5, tzinfo=dt.timezone.utc), "clock": dt.time(1, 2, 3),
                   "uid": "11111111-2222-3333-4444-555555555555", "tags": ["x", "y"], "ip": "10.0.0.1", "ok": True},
    "mysql": {**SHARED, "flags": 5, "wide": "18446744073709551615", "kind": "a"},  # Arrow takes no whole number from 2**63
}


def _put(kind, table, columns, *rows):
    name = table if table.startswith("bug691_s.") else QUOTE[kind](table)
    _as_owner(kind, f"DROP TABLE IF EXISTS {name}", f"CREATE TABLE {name} ({columns})",
              *(f"INSERT INTO {name} VALUES ({row})" for row in rows))


@pytest.fixture(autouse=True)
def _clean(kind):
    _login(kind)
    yield
    for table in (TABLE, "user", "Größe \"1\" `x`; --"):
        _as_owner(kind, f"DROP TABLE IF EXISTS {QUOTE[kind](table)}")
    if kind == "postgresql":
        _as_owner(kind, "DROP SCHEMA IF EXISTS bug691_s CASCADE")


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    monkeypatch.setenv("AURA_CONNECTORS_ALLOW_PRIVATE_HOSTS", "true")
    monkeypatch.setenv("AURA_UPLOADS_ROOT", str(tmp_path / "uploads"))
    monkeypatch.setenv("GATEWAY_DATABASE_URL", f"sqlite+aiosqlite:///{(tmp_path / 'gateway.db').as_posix()}")
    monkeypatch.setattr(metadata_db, "DATABASE_URL", f"sqlite+aiosqlite:///{(tmp_path / 'uasr.db').as_posix()}")
    for module in (persistence, metadata_db):
        monkeypatch.setattr(module, "_engine", None)
        monkeypatch.setattr(module, "_session_factory", None)
    monkeypatch.setattr(persistence, "_schema_initialized", False)
    # A pool that another test file opened belongs to that file's event loop.
    monkeypatch.setattr(queries, "_pg_pool_registry", {})
    monkeypatch.setattr(queries, "_pg_pool_lru", [])
    reset_storage_backend()
    app = FastAPI()
    app.include_router(connections.router)
    app.include_router(queries.router)
    register_exception_handlers(app)
    with TestClient(app) as client:  # one event loop for all requests; this app has no lifespan to start
        yield client
        client.portal.call(queries.close_all_pg_pools)
        client.portal.call(persistence.close_database)
        if metadata_db._engine is not None:
            client.portal.call(metadata_db._engine.dispose)
    reset_storage_backend()


def _saved(gateway, kind):
    answer = gateway.post("/connections", json={"name": f"shop {uuid.uuid4()}", "type": kind, **_login(kind)})
    assert answer.status_code == 200, answer.text
    return f"/connections/{answer.json()['connection']['id']}"


def _copy(gateway, kind, table):
    answer = gateway.post(f"{_saved(gateway, kind)}/sync", json={"table_name": table})
    assert answer.status_code == 200, answer.text
    path = get_storage_backend().tenant_dir("default") / answer.json()["file_name"]
    with duckdb.connect() as db:
        db.execute("SET TimeZone = 'UTC'")
        rows = db.execute("SELECT * FROM read_parquet(?)", [str(path)])
        return [dict(zip([d[0] for d in rows.description], row)) for row in rows.fetchall()]


@KINDS
def test_a_copied_table_keeps_every_value(gateway, kind):
    nothing = "2" + ", NULL" * (len(COPIED[kind]) - 1)
    _put(kind, TABLE, COLUMNS[kind], ROW[kind], nothing)
    whole, empty = _copy(gateway, kind, TABLE)
    assert whole == COPIED[kind]
    assert empty == {**dict.fromkeys(COPIED[kind]), "id": 2}


@KINDS
def test_an_empty_table_is_copied_with_its_columns(gateway, kind):
    _put(kind, TABLE, COLUMNS[kind])
    assert _copy(gateway, kind, TABLE) == []
    file = next(get_storage_backend().tenant_dir("default").glob("*.parquet"))
    with duckdb.connect() as db:
        described = db.execute("DESCRIBE SELECT * FROM read_parquet(?)", [str(file)]).fetchall()
    assert {column[0] for column in described} == set(COPIED[kind])


@KINDS
def test_every_type_can_be_shown(gateway, kind):
    _put(kind, TABLE, COLUMNS[kind], ROW[kind])
    source = {"connector_type": kind, "connector_config": _login(kind)}
    profile = gateway.post(f"/connectors/{kind}/profile", json={**source, "table_name": TABLE})
    assert profile.status_code == 200 and set(profile.json()["columns_profile"]) == set(COPIED[kind])
    answer = gateway.post("/execute/query", json={**source, "query": f"SELECT * FROM {QUOTE[kind](TABLE)}"}).json()
    assert answer["success"], answer
    assert (answer["data"][0]["took"], answer["data"][0]["raw"]) == ("-01:00:00", "0x00ff")


@KINDS
@pytest.mark.parametrize("table", [TABLE, "user", "Größe \"1\" `x`; --"])
def test_a_table_may_have_any_name(gateway, kind, table):
    _put(kind, table, "id int, name varchar(20)", "7, 'Zoe'")
    schema = gateway.get(f"{_saved(gateway, kind)}/schema").json()
    assert table.lower() in [name.lower() for name in schema["tables"]]  # MySQL on Windows keeps no capitals
    assert _copy(gateway, kind, table) == [{"id": 7, "name": "Zoe"}]

    db = duckdb.connect(":memory:")
    source = PipelineSource(type=SourceType(kind), connection=_login(kind), table=table)
    asyncio.run(PipelineEngine()._load_db_source(db, source))
    assert db.execute("SELECT * FROM source_data").fetchall() == [(7, "Zoe")]


@KINDS
def test_an_unknown_table_is_named(gateway, kind):
    answer = gateway.post(f"{_saved(gateway, kind)}/sync", json={"table_name": "ordrs"})
    assert answer.status_code == (404 if kind == "postgresql" else 502)
    assert "ordrs" in answer.text


@pytest.mark.parametrize("kind", ["postgresql"])
def test_a_table_outside_the_public_schema(gateway, kind):
    _as_owner(kind, "DROP SCHEMA IF EXISTS bug691_s CASCADE", "CREATE SCHEMA bug691_s")
    _put(kind, "bug691_s.invoices", "id int, total numeric(8,2)", "1, 9.50")
    _as_owner(kind, "CREATE MATERIALIZED VIEW bug691_s.sums AS SELECT sum(total) AS s FROM bug691_s.invoices")
    schema = gateway.get(f"{_saved(gateway, kind)}/schema").json()
    assert {"bug691_s.invoices", "bug691_s.sums"} <= set(schema["tables"])
    assert _copy(gateway, kind, "bug691_s.invoices") == [{"id": 1, "total": Decimal("9.50")}]
    assert _copy(gateway, kind, "bug691_s.sums") == [{"s": Decimal("9.50")}]


@pytest.mark.parametrize("kind", ["postgresql"])
def test_a_pipeline_reads_lists_and_very_long_numbers(kind, monkeypatch):
    monkeypatch.setenv("AURA_CONNECTORS_ALLOW_PRIVATE_HOSTS", "true")
    _put(kind, TABLE, "ids uuid[], amounts numeric[], days date[], huge numeric",
         "'{11111111-2222-3333-4444-555555555555}', '{1.5}', '{2026-01-02}', 123456789012345678901234567890123456789012345")
    db = duckdb.connect(":memory:")
    asyncio.run(PipelineEngine()._load_db_source(db, PipelineSource(
        type=SourceType(kind), connection=_login(kind), table=TABLE)))
    assert db.execute("SELECT * FROM source_data").fetchall() == [(
        '["11111111-2222-3333-4444-555555555555"]', "[1.5]", '["2026-01-02"]', "123456789012345678901234567890123456789012345")]


@KINDS
def test_uasr_watches_a_real_table(gateway, kind, monkeypatch):
    """The gateway's route and UASR's own app; only the network between them is left out."""
    monkeypatch.setattr(service, "_detector", DriftDetector())
    client = httpx.AsyncClient
    monkeypatch.setattr(connections.httpx, "AsyncClient", lambda **k: client(transport=httpx.ASGITransport(service.app), **k))
    gateway.portal.call(init_uasr_db)

    def watch(first_id, times):
        amounts = [Decimal(100 + (i * 7919) % 900) / 10 * times for i in range(300)]
        row = ROW[kind].split(",", 3)
        _put(kind, TABLE, COLUMNS[kind], *(f"{first_id + i}, {row[1]}, {a}, {row[3]}" for i, a in enumerate(amounts)))
        answer = gateway.post(f"/connectors/{kind}/ingest", json={"connector_config": _login(kind), "table_name": TABLE})
        assert answer.status_code == 200, answer.text
        assert answer.json()["total_rows"] == 300
        return answer.json()["drift_events"]

    assert watch(1, times=1) == 0
    assert watch(301, times=1) == 0
    assert watch(601, times=100) == 1
