"""AURA only reads from a connected database, whatever the query says (BUG-687).

Tier B: real servers (AURA_PG_TEST_DSN, AURA_MYSQL_TEST_DSN). CI's PostgreSQL lane has both."""
from __future__ import annotations

import asyncio
import os
from urllib.parse import urlparse

import asyncpg
import duckdb
import pymysql
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api_gateway.routers import queries
from pipeline.engine import PipelineEngine, _client_error
from pipeline.models import PipelineSource, SourceType

DSN = {"postgresql": os.getenv("AURA_PG_TEST_DSN"), "mysql": os.getenv("AURA_MYSQL_TEST_DSN")}
TABLE = "bug687_orders"


def _login(kind):
    if not DSN[kind]:
        pytest.skip(f"needs a real {kind} server")
    u = urlparse(DSN[kind])
    return {"host": u.hostname, "port": u.port, "username": u.username, "password": u.password or "",
            "database": u.path.lstrip("/")}


def _as_owner(kind, *statements):
    """Run statements next to AURA, each committed; the first value of the last one's first row."""
    c = _login(kind)
    if kind == "mysql":
        with pymysql.connect(host=c["host"], port=c["port"], user=c["username"], password=c["password"],
                             database=c["database"], autocommit=True) as conn, conn.cursor() as cur:
            for statement in statements:
                cur.execute(statement)
            return (cur.fetchone() or [None])[0]

    async def run():
        conn = await asyncpg.connect(host=c["host"], port=c["port"], user=c["username"], password=c["password"],
                                     database=c["database"])
        try:
            return [await conn.fetchval(statement) for statement in statements][-1]
        finally:
            await conn.close()

    return asyncio.run(run())


@pytest.fixture(autouse=True)
def _five_orders(request, monkeypatch):
    monkeypatch.setenv("AURA_CONNECTORS_ALLOW_PRIVATE_HOSTS", "true")
    kind = request.getfixturevalue("kind")
    # MyISAM has no transactions, so nothing there could be rolled back afterwards.
    engine = " ENGINE=MyISAM" if kind == "mysql" else ""
    _as_owner(kind, f"DROP TABLE IF EXISTS {TABLE}", f"CREATE TABLE {TABLE} (id INT){engine}",
              f"INSERT INTO {TABLE} VALUES (1), (2), (3), (4), (5)")
    yield
    _as_owner(kind, f"DROP TABLE IF EXISTS {TABLE}")


def _load(kind, query):
    db = duckdb.connect(":memory:")
    source = PipelineSource(type=SourceType(kind), connection=_login(kind), query=query)
    asyncio.run(PipelineEngine()._load_db_source(db, source))
    return db.execute("SELECT * FROM source_data").fetchall()


@pytest.mark.parametrize("kind, query", [
    ("postgresql", f"WITH gone AS (DELETE FROM {TABLE} RETURNING id) SELECT * FROM gone"),
    ("mysql", f"DELETE FROM {TABLE}"),
    ("mysql", f"DROP TABLE {TABLE}; SELECT 1 AS x"),
    ("mysql", f"COMMIT; DELETE FROM {TABLE}; COMMIT; SELECT 1 AS x"),
])
def test_a_source_query_that_writes_is_refused_and_the_run_says_so(kind, query):
    with pytest.raises(Exception) as refused:
        _load(kind, query)
    assert _as_owner(kind, f"SELECT COUNT(*) FROM {TABLE}") == 5
    assert "read-only transaction" in _client_error(refused.value).lower().replace("read only", "read-only")


@pytest.mark.parametrize("kind", ["postgresql", "mysql"])
def test_a_source_query_that_reads_still_works(kind):
    query = f"WITH big AS (SELECT id FROM {TABLE} WHERE id > 3) SELECT id FROM big UNION SELECT 0 AS id ORDER BY id"
    assert _load(kind, query) == [(0,), (4,), (5,)]


@pytest.mark.parametrize("kind", ["postgresql", "mysql"])
def test_a_mistake_in_a_query_is_named(kind):
    query = f"SELECT idd FROM {TABLE}"
    with pytest.raises(Exception) as refused:
        _load(kind, query)
    assert "idd" in _client_error(refused.value)

    app = FastAPI()
    app.include_router(queries.router)
    answer = TestClient(app).post("/execute/query", json={
        "connector_type": kind, "connector_config": _login(kind), "query": query}).json()
    assert answer["success"] is False and "idd" in answer["error"]
