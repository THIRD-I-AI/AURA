"""What a database hands over, made fit for JSON, DuckDB and a file's name (BUG-691 to BUG-697). No server needed."""
from __future__ import annotations

import datetime as dt
import ipaddress
import json
import uuid
from decimal import Decimal

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agents.specialists.execution_agent import ExecutionAgent
from api_gateway.routers import connections, queries
from api_gateway.routers.connections import _safe_filename_component
from shared.db_values import arrow_column, as_text, json_safe
from shared.middleware import register_exception_handlers

NAN = float("nan")
ID = uuid.UUID("11111111-2222-3333-4444-555555555555")


@pytest.mark.parametrize("cell, sent", [
    (None, None), (True, True), (7, 7), ("Zoë", "Zoë"), (0.1, 0.1), (Decimal("12.50"), Decimal("12.50")),
    (NAN, None), (float("-inf"), None), (Decimal("NaN"), None),
    (dt.datetime(2026, 1, 2, 3, 4, 5), "2026-01-02T03:04:05"), (dt.date(2026, 1, 2), "2026-01-02"), (dt.time(3, 4), "03:04:00"),
    (dt.timedelta(hours=26), "26:00:00"), (dt.timedelta(hours=-1), "-01:00:00"),
    (dt.timedelta(seconds=1, microseconds=5), "00:00:01.000005"),
    (b"\x00\xff", "0x00ff"), (b"plain text\n", "plain text\n"), (b"\x01\x02", "0x0102"), (memoryview(b"\xfe"), "0xfe"),
    (ID, str(ID)), (ipaddress.ip_network("10.0.0.0/8"), "10.0.0.0/8"),
    ({"a": [NAN, ID], b"\xff": (1, 2)}, {"a": [None, str(ID)], "0xff": [1, 2]}),
])
def test_a_cell_for_json(cell, sent):
    assert json_safe(cell) == sent
    json.dumps(json_safe(cell), allow_nan=False, default=float)


@pytest.mark.parametrize("values, read", [
    ([2**62 + 1, None], [2**62 + 1, None]),
    ([Decimal("0.1234567890123456789"), None], [Decimal("0.1234567890123456789"), None]),
    ([Decimal("9" * 45)], ["9" * 45]),
    ([2**63, 1], [str(2**63), "1"]),
    ([ID, None], [str(ID), None]),
    ([1, "x"], ["1", "x"]),
    ([[1, 2], None], [[1, 2], None]),
    ([None, None], [None, None]),
    ([b"\x00\xff"], [b"\x00\xff"]),
])
def test_a_column_reads_back_as_it_was(tmp_path, values, read):
    table = pa.table({"v": arrow_column(values)})
    pq.write_table(table, tmp_path / "v.parquet")
    with duckdb.connect() as db:
        db.register("v_rows", table)
        for source in ("v_rows", f"'{(tmp_path / 'v.parquet').as_posix()}'"):
            assert [row[0] for row in db.execute(f"SELECT v FROM {source}").fetchall()] == read


def test_a_cell_for_chat():
    cells = [NAN, b"\xff", Decimal("12.5"), ID]
    assert [ExecutionAgent._serialize_value(None, cell) for cell in cells] == [None, "0xff", 12.5, str(ID)]


def test_a_list_or_an_object_as_text_is_json():
    assert as_text([ID, Decimal("1.5"), None]) == f'["{ID}", 1.5, null]'


def test_two_names_never_share_a_snapshot():
    names = ["Shop 1", "Shop_1", "Shop-1", "shop.1", "店", "注文", "a/b", "a_b", "..", ".", " ", "x" * 200, "x" * 201, "ü" * 100]
    parts = [_safe_filename_component(name) for name in names]
    assert len(set(parts)) == len(names)
    assert parts[:6] == names[:6]
    for part in parts:
        assert not set(part) & set('/\\:*?"<>|\0') and part.strip(". ") == part and 0 < len(part.encode()) <= 90


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("AURA_UPLOADS_ROOT", str(tmp_path))
    from shared.storage import get_storage_backend, reset_storage_backend
    reset_storage_backend()
    get_storage_backend().write("default", "sales.csv", b"id,amount\n1,2.5\n2,nan\n")
    path = get_storage_backend().tenant_dir("default") / "dbt.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute('''CREATE SCHEMA marts; CREATE TABLE marts."Order Items" (id INT); CREATE TABLE "user" (id INT);
                   INSERT INTO marts."Order Items" VALUES (7); INSERT INTO "user" VALUES (8)''')
    app = FastAPI()
    app.include_router(connections.router)
    app.include_router(queries.router)
    register_exception_handlers(app)
    yield TestClient(app), {"database": str(path)}
    reset_storage_backend()


def test_a_cell_that_is_not_a_number_does_not_fail_the_answer(client):
    answer = client[0].post("/execute", json={"sql": r"SELECT *, '\xFF'::BLOB AS b FROM sales ORDER BY id"})
    assert answer.status_code == 200, answer.text
    assert [(row["amount"], row["b"]) for row in answer.json()["data"]] == [(2.5, "0xff"), (None, "0xff")]


def test_the_tables_of_every_schema_of_a_duckdb_file(client):
    http, source = client
    assert http.post("/connectors/duckdb/tables", json=source).json()["tables"] == ["user", "marts.Order Items"]
    body = {"connector_type": "duckdb", "connector_config": source}
    for table in ("user", "marts.Order Items", "MARTS.order items"):
        profile = http.post("/connectors/duckdb/profile", json={**body, "table_name": table}).json()
        assert (profile["rows"], profile["columns"]) == (1, 1), profile
    missing = http.post("/connectors/duckdb/profile", json={**body, "table_name": "marts.orders"})
    assert missing.status_code == 404 and "marts.orders" in missing.text
