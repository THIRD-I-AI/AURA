"""A database connection that fails says why, and does not keep the user waiting (BUG-678).

Small servers answer the real drivers with the messages that PostgreSQL and MySQL send."""
from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import socketserver
import struct
import sys
import threading
import time
import uuid
from urllib.parse import urlparse

import pymysql
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api_gateway.routers import connections, queries
from connectors import mysql_connector, postgresql_connector
from connectors.base import ConnectorConfig, SourceType
from connectors.connect_failure import why_connect_failed
from pipeline.engine import PipelineEngine, _client_error
from pipeline.models import PipelineSink, PipelineSource, SinkType
from pipeline.models import SourceType as PipelineSourceType
from pipeline.streaming.sinks.database_sink import DatabaseSink
from shared.connector_policy import ConnectorPolicyError, open_connector, require_allowed_host
from shared.error_handler import sanitize_error
from tests.test_db_tls_bug560 import _FakePostgresTLS, _self_signed

_SSL_REQUEST = struct.pack(">I", 80877103)
_DRIVER_TEXT = b'something about "alice" and /srv/data'
_NO_DATABASE = "no database with this name"


def _postgres(code):
    def talk(sock):
        while head := sock.recv(4, socket.MSG_WAITALL):
            body = sock.recv(struct.unpack(">I", head)[0] - 4, socket.MSG_WAITALL)
            if body != _SSL_REQUEST:
                error = b"SFATAL\0VFATAL\0C" + code.encode() + b"\0M" + _DRIVER_TEXT + b"\0\0"
                sock.sendall(b"E" + struct.pack(">I", len(error) + 4) + error)
                return
            sock.sendall(b"N")
    return talk


def _mysql(code, *, instead_of_greeting=False):
    def packet(number, body):
        return struct.pack("<I", len(body))[:3] + bytes([number]) + body

    def talk(sock):
        if instead_of_greeting:
            sock.sendall(packet(0, b"\xff" + struct.pack("<H", code) + _DRIVER_TEXT))
            return
        sock.sendall(packet(0, b"\x0a8.0.36\0" + struct.pack("<I", 7) + b"12345678\0" + struct.pack("<H", 0x8209)
                            + b"\x21\x02\0" + struct.pack("<H", 0x8) + b"\x15" + b"\0" * 10 + b"123456789012\0"
                            + b"mysql_native_password\0"))
        if sock.recv(1024):
            sock.sendall(packet(2, b"\xff" + struct.pack("<H", code) + b"#HY000" + _DRIVER_TEXT))
    return talk


def _hangs_up_during_the_login(sock):
    sock.recv(8, socket.MSG_WAITALL)
    sock.sendall(b"N")
    sock.recv(1024)


def _silent(sock):
    while sock.recv(1024):
        pass


def _web_server(sock):
    sock.recv(1024)
    sock.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")


@contextlib.contextmanager
def _server(talk):
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            with contextlib.suppress(OSError):
                talk(self.request)

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        try:
            yield server.server_address[1]
        finally:
            server.shutdown()


def _target(port, **more):
    return {"host": "127.0.0.1", "port": port, "username": "alice", "password": "x", "database": "shop", **more}


def _reason(kind, target):
    async def attempt():
        config = ConnectorConfig(source_type=SourceType(kind), name="shop", **target)
        connector = await open_connector(kind, config, files_root=None)
        assert await connector.connect() is False
        return connector.connect_error

    return asyncio.run(attempt())


@pytest.fixture(autouse=True)
def _local_test_server(monkeypatch):
    monkeypatch.setenv("AURA_CONNECTORS_ALLOW_PRIVATE_HOSTS", "true")


@pytest.mark.parametrize("kind, answer, says", [
    ("postgresql", _postgres("28P01"), "user name or the password"),
    ("postgresql", _postgres("28000"), "does not let this user in"),
    ("postgresql", _postgres("3D000"), _NO_DATABASE),
    ("postgresql", _postgres("42501"), "may not open this database"),
    ("postgresql", _postgres("53300"), "no free connection"),
    ("postgresql", _postgres("57P03"), "starting"),
    ("postgresql", _postgres("XX000"), "server log"),
    ("postgresql", _web_server, "not a PostgreSQL server"),
    ("postgresql", lambda sock: None, "closed the connection"),
    ("postgresql", _hangs_up_during_the_login, "closed the connection"),
    ("mysql", _mysql(1045), "user name or the password"),
    ("mysql", _mysql(1130, instead_of_greeting=True), "from AURA's address"),
    ("mysql", _mysql(1049), _NO_DATABASE),
    ("mysql", _mysql(1044), "may not open this database"),
    ("mysql", _mysql(1040, instead_of_greeting=True), "no free connection"),
    ("mysql", _mysql(3159), "only encrypted"),
    ("mysql", _mysql(1235), "read-only"),
    ("mysql", _mysql(1105), "server log"),
    ("mysql", lambda sock: None, "closed the connection"),
])
def test_a_refusal_is_explained_without_the_words_of_the_driver(kind, answer, says):
    with _server(answer) as port:
        reason = _reason(kind, _target(port))
    assert says in reason
    assert "alice" not in reason and "/srv" not in reason


def test_the_number_of_a_mysql_error_counts_and_not_its_sql_state():
    wrong_password = pymysql.err.OperationalError(1045, "Access denied")
    wrong_password.sqlstate = "28000"  # set by the driver itself since PyMySQL 1.2
    assert "user name or the password" in why_connect_failed(wrong_password, encrypted=False)


@pytest.mark.parametrize("kind", ["postgresql", "mysql"])
def test_nobody_waits_for_a_server_that_does_not_answer(kind, monkeypatch):
    for module in (postgresql_connector, mysql_connector):
        assert module.CONNECT_TIMEOUT_S == 10
        monkeypatch.setattr(module, "CONNECT_TIMEOUT_S", 0.3)
    started = time.monotonic()
    with _server(_silent) as port:
        assert "did not answer" in _reason(kind, _target(port))
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("kind", ["postgresql", "mysql"])
def test_a_closed_port_is_not_a_firewall(kind):
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    assert "Nothing accepts connections" in _reason(kind, _target(port))


@pytest.mark.parametrize("kind", ["postgresql", "mysql"])
def test_a_misspelled_name_is_named_as_that(kind):
    assert "name could not be found" in _reason(kind, _target(5432, host="no-such-server.invalid"))


@pytest.mark.parametrize("kind, answer", [("postgresql", _postgres("28P01")), ("mysql", _mysql(1045))])
def test_a_server_without_encryption_is_named_as_that(kind, answer):
    with _server(answer) as port:
        assert "no encrypted connection" in _reason(kind, _target(port, tls_mode="require"))


def test_a_certificate_that_cannot_be_checked_is_named_as_that():
    server = _FakePostgresTLS(*_self_signed("db.example.com"))
    assert "certificate" in _reason("postgresql", _target(server.port, ssl=True))


@pytest.fixture
def client():
    from connectors import main as service

    app = FastAPI()
    app.include_router(connections.router, prefix="/api/v1")
    app.include_router(queries.router, prefix="/api/v1")
    app.mount("/service", service.app)
    with TestClient(app) as client:
        yield client


def _save(client, kind, target):
    response = client.post("/api/v1/connections", json={"name": f"shop {uuid.uuid4()}", "type": kind, **target})
    assert response.status_code == 200, response.text
    return f"/api/v1/connections/{response.json()['connection']['id']}"


def _start_stream_sink(client, target):
    with pytest.raises(Exception) as failed:
        asyncio.run(DatabaseSink({**target, "user": target["username"], "connector": "postgresql"}).start())
    return sanitize_error(failed.value)


def _run(step):
    with pytest.raises(Exception) as failed:
        asyncio.run(step)
    return _client_error(failed.value)


_CALLERS = {
    "test of new settings": lambda c, t: c.post("/api/v1/connectors/postgresql/test", json=t).json()["error"],
    "tables": lambda c, t: c.post("/api/v1/connectors/postgresql/tables", json=t).json()["detail"],
    "profile": lambda c, t: c.post("/api/v1/connectors/postgresql/profile", json={
        "connector_type": "postgresql", "connector_config": t, "table_name": "orders"}).json()["detail"],
    "ingest": lambda c, t: c.post("/api/v1/connectors/postgresql/ingest", json={
        "connector_config": t, "table_name": "orders"}).json()["detail"],
    "test of a saved one": lambda c, t: c.post(_save(c, "postgresql", t) + "/test").json()["message"],
    "schema of a saved one": lambda c, t: c.get(_save(c, "postgresql", t) + "/schema").json()["error"],
    "sync": lambda c, t: c.post(_save(c, "postgresql", t) + "/sync", json={"table_name": "orders"}).json()["detail"],
    "query": lambda c, t: c.post("/api/v1/execute/query", json={
        "connector_type": "postgresql", "connector_config": t, "query": "SELECT 1"}).json()["error"],
    "pipeline source": lambda c, t: _run(PipelineEngine()._load_db_source(None, PipelineSource(
        type=PipelineSourceType.POSTGRESQL, connection=t, table="orders"))),
    "pipeline sink": lambda c, t: _run(PipelineEngine()._write_pg_sink(None, "final", PipelineSink(
        type=SinkType.POSTGRESQL, connection=t, table="orders"), None)),
    "stream sink": _start_stream_sink,
    "service: test": lambda c, t: c.post("/service/test", json={
        "connector_type": "postgresql", "config": t}).json()["error"],
    "service: tables": lambda c, t: c.post("/service/tables", json={
        "connector_type": "postgresql", "config": t}).json()["detail"],
    "service: introspect": lambda c, t: c.post("/service/introspect", json={
        "connector_type": "postgresql", "config": t}).json()["detail"],
}


@pytest.mark.parametrize("caller", _CALLERS)
def test_every_place_that_connects_passes_the_reason_on(client, caller):
    with _server(_postgres("3D000")) as port:
        assert _NO_DATABASE in _CALLERS[caller](client, _target(port))


def test_a_query_on_mysql_passes_the_reason_on(client):
    with _server(_mysql(1049)) as port:
        answer = client.post("/api/v1/execute/query", json={
            "connector_type": "mysql", "connector_config": _target(port), "query": "SELECT 1"}).json()
    assert answer["success"] is False and _NO_DATABASE in answer["error"]


def test_a_saved_connection_that_is_refused_before_it_connects_says_why_too(client):
    saved = _save(client, "postgresql", _target(1, ssl=True, extra={"tls_ca_pem": "not a certificate"}))
    test, schema = client.post(saved + "/test").json(), client.get(saved + "/schema").json()
    assert "tls_ca_pem" in test["message"] and "tls_ca_pem" in schema["error"]


def test_a_saved_mysql_connection_without_a_port_does_not_use_the_one_of_postgresql():
    assert connections._stored_connector_config({"type": "mysql", "name": "shop"}, None, {}).port is None


def test_a_name_that_does_not_exist_is_not_called_private(monkeypatch):
    monkeypatch.delenv("AURA_CONNECTORS_ALLOW_PRIVATE_HOSTS")
    with pytest.raises(ConnectorPolicyError, match="was not found, or"):
        asyncio.run(require_allowed_host("postgresql", "no-such-server.invalid"))


@pytest.mark.skipif(not os.getenv("AURA_PG_TEST_DSN"), reason="needs Postgres (AURA_PG_TEST_DSN)")
def test_a_real_server_is_understood_too():
    dsn = urlparse(os.environ["AURA_PG_TEST_DSN"])
    real = {"host": dsn.hostname, "port": dsn.port or 5432, "username": dsn.username, "password": dsn.password or "",
            "database": dsn.path.lstrip("/")}
    assert _NO_DATABASE in _reason("postgresql", {**real, "database": "no_such_database"})
    unknown_user = _reason("postgresql", {**real, "username": "nobody_like_this"})
    assert "user name or the password" in unknown_user or "does not let this user in" in unknown_user
