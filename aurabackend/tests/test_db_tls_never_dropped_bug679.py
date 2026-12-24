"""A connection that was asked to be encrypted never sends its login in plain text (BUG-679).

Two small servers speak just enough PostgreSQL and MySQL to say that they offer no encryption, and note the login
if the client sends it anyway."""
from __future__ import annotations

import asyncio
import os
import struct
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from connectors.base import ConnectorConfig, SourceType
from pipeline.engine import PipelineEngine
from pipeline.models import PipelineSink, PipelineSource, SinkType
from pipeline.models import SourceType as PipelineSourceType
from shared.connector_policy import open_connector
from shared.db_tls import TLSConfigError

_SSL_REQUEST = struct.pack(">I", 80877103)
_MYSQL_SSL = 0x800


def _mysql_greeting(offers: int) -> bytes:
    capabilities = 0x8209 | offers  # protocol 4.1, native password
    return (b"\x0a8.0.36\0" + struct.pack("<I", 7) + b"12345678\0" + struct.pack("<H", capabilities)
            + b"\x21\x02\0" + struct.pack("<H", 0x8) + b"\x15" + b"\0" * 10 + b"123456789012\0"
            + b"mysql_native_password\0")


async def _postgres(logins, reader, writer):
    while head := await reader.read(4):
        body = await reader.readexactly(struct.unpack(">I", head)[0] - 4)
        if body != _SSL_REQUEST:
            logins.append(body)
            break
        writer.write(b"N")
    writer.close()


async def _mysql(logins, reader, writer, offers=0):
    greeting = _mysql_greeting(offers)
    writer.write(struct.pack("<I", len(greeting)) + greeting)
    if login := await reader.read(1024):
        logins.append(login)
    writer.close()


async def _logins_seen(server, attempt, tls) -> list:
    """What a server that hangs up after the first message was sent, which must count as a failed attempt."""
    logins: list = []
    listener = await asyncio.start_server(lambda r, w: server(logins, r, w), "127.0.0.1", 0)
    target = {"host": "127.0.0.1", "port": listener.sockets[0].getsockname()[1], "database": "shop",
              "username": "alice", "password": "secret", **tls}
    try:
        assert not await attempt(target)
    except Exception as exc:  # noqa: BLE001 -- how a caller reports the failure is not the subject here
        assert not isinstance(exc, (AssertionError, TypeError, AttributeError)), exc
    finally:
        listener.close()
    return logins


def _connection(kind):
    async def attempt(target):
        config = ConnectorConfig(source_type=SourceType(kind), name="saved", **target)
        return await (await open_connector(kind, config, files_root=None)).connect()
    return attempt


def _pipeline_source(kind):
    async def attempt(target):
        source = PipelineSource(type=PipelineSourceType(kind), connection=target, table="orders")
        return await PipelineEngine()._load_db_source(None, source)
    return attempt


async def _pipeline_sink(target):
    sink = PipelineSink(type=SinkType.POSTGRESQL, connection=target, table="orders")
    return await PipelineEngine()._write_pg_sink(None, "final", sink, None)


async def _direct_query(target):
    from api_gateway.routers.queries import _get_or_create_pg_pool

    return await _get_or_create_pg_pool(ConnectorConfig(source_type=SourceType.POSTGRESQL, name="query", **target))


async def _stream_sink(target):
    from pipeline.streaming.sinks.database_sink import DatabaseSink

    return await DatabaseSink({**target, "user": target["username"], "connector": "postgresql"}).start()


_ROUTES = {
    "saved PostgreSQL connection": (_postgres, _connection("postgresql")),
    "saved MySQL connection": (_mysql, _connection("mysql")),
    "pipeline from PostgreSQL": (_postgres, _pipeline_source("postgresql")),
    "pipeline from MySQL": (_mysql, _pipeline_source("mysql")),
    "pipeline into PostgreSQL": (_postgres, _pipeline_sink),
    "query on PostgreSQL": (_postgres, _direct_query),
    "stream into PostgreSQL": (_postgres, _stream_sink),
}


@pytest.fixture(autouse=True)
def _local_test_server(monkeypatch):
    monkeypatch.setenv("AURA_CONNECTORS_ALLOW_PRIVATE_HOSTS", "true")


@pytest.mark.asyncio
@pytest.mark.parametrize("tls", [{"tls_mode": "verify-full"}, {"tls_mode": "require"}, {"ssl": True}], ids=str)
@pytest.mark.parametrize("route", _ROUTES)
async def test_no_login_is_sent_to_a_server_that_offers_no_encryption(route, tls):
    assert await _logins_seen(*_ROUTES[route], tls) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("route", _ROUTES)
async def test_a_connection_that_asks_for_none_still_works_without(route):
    assert len(await _logins_seen(*_ROUTES[route], {})) == 1


@pytest.mark.asyncio
async def test_mysql_starts_encryption_before_the_login_when_the_server_offers_it():
    async def offering(logins, reader, writer):
        await _mysql(logins, reader, writer, offers=_MYSQL_SSL)

    [sent] = await _logins_seen(offering, _connection("mysql"), {"tls_mode": "require"})
    asks_for_tls, after_it = sent[:4 + 32], sent[4 + 32:]  # one read may return both
    assert asks_for_tls[:4] == b"\x20\x00\x00\x01" and after_it[:2] in (b"", b"\x16\x03")
    assert b"alice" not in sent


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", [{"sslmode": "require"}, {"ssl": "require"}, {"tls_mode": "verify-ca"}], ids=str)
@pytest.mark.parametrize("route", ["pipeline from PostgreSQL", "pipeline into PostgreSQL", "stream into PostgreSQL"])
async def test_a_setting_that_cannot_be_kept_is_refused_not_left_out(route, setting):
    _, attempt = _ROUTES[route]
    with pytest.raises(TLSConfigError, match="tls_mode"):
        await attempt({"host": "127.0.0.1", "port": 1, "username": "alice", **setting})


def test_a_query_that_asks_for_encryption_does_not_get_an_unencrypted_pool():
    from api_gateway.routers.queries import _pg_pool_key

    target = {"source_type": SourceType.POSTGRESQL, "name": "query", "host": "db.example.com", "username": "alice"}
    settings = [{}, {"ssl": True}, {"tls_mode": "require"}, {"ssl": True, "tls_ca_pem": "another authority"}]
    assert len({_pg_pool_key(ConnectorConfig(**target, **tls)) for tls in settings}) == len(settings)
