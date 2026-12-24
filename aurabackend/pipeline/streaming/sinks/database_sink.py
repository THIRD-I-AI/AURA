"""
Database Sink – Upsert window results into a relational table
==============================================================
Supports DuckDB (in-proc) and PostgreSQL via asyncpg.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict

from pipeline.streaming.models import WindowState
from pipeline.streaming.sinks.base import BaseSink
from shared.connector_policy import open_connector
from shared.db_tls import tls_settings
from shared.exceptions import DatabaseError
from shared.sql_identifiers import quote_identifier

logger = logging.getLogger("aura.streaming.sink.database")

_PG_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS {table} (
    pipeline_id    VARCHAR(255),
    window_key     VARCHAR(512),
    window_start   TIMESTAMP,
    window_end     TIMESTAMP,
    event_count    INTEGER,
    aggregations   JSONB,
    inserted_at    TIMESTAMP DEFAULT NOW(),
    UNIQUE (pipeline_id, window_key)
)
"""

# BUG-129: this module's docstring/label promise "upsert" semantics, but a
# plain INSERT duplicates rows on any legitimate window re-fire (BUG-092's
# reopen-and-merge path, BUG-125's sliding/session port). ON CONFLICT DO
# UPDATE, keyed by the same (pipeline_id, window_key) UNIQUE constraint
# above, makes a re-fire of the same window replace its row instead of
# adding a duplicate one.
_PG_INSERT = """
INSERT INTO {table} (pipeline_id, window_key, window_start, window_end, event_count, aggregations)
VALUES ($1, $2, $3, $4, $5, $6::jsonb)
ON CONFLICT (pipeline_id, window_key) DO UPDATE SET
    window_start = EXCLUDED.window_start,
    window_end = EXCLUDED.window_end,
    event_count = EXCLUDED.event_count,
    aggregations = EXCLUDED.aggregations,
    inserted_at = NOW()
"""


class DatabaseSink(BaseSink):

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        self._table = config.get("table", "streaming_results")
        self._quoted_table = quote_identifier(self._table)
        self._connector_type = config.get("connector", "duckdb")
        self._conn: Any = None

    async def start(self) -> None:
        if self._connector_type == "duckdb":
            import duckdb

            db_path = self.config.get("path", ":memory:")

            def _connect_and_create() -> Any:
                conn = duckdb.connect(db_path)
                conn.execute(f"""
                    CREATE TABLE IF NOT EXISTS {self._quoted_table} (
                        pipeline_id    VARCHAR,
                        window_key     VARCHAR,
                        window_start   TIMESTAMP,
                        window_end     TIMESTAMP,
                        event_count    INTEGER,
                        aggregations   VARCHAR,
                        inserted_at    TIMESTAMP DEFAULT current_timestamp,
                        UNIQUE (pipeline_id, window_key)
                    )
                """)
                return conn

            # BUG-085: duckdb.connect() and conn.execute() are synchronous,
            # blocking calls -- the deployment runs one uvicorn worker, so
            # running them inline would freeze every concurrent tenant's
            # request for the duration (see .claude/rules/backend.md).
            self._conn = await asyncio.to_thread(_connect_and_create)
        elif self._connector_type == "postgresql":
            from connectors import ConnectorConfig, PostgreSQLConnector, SourceType

            if self.config.get("dsn"):
                # BUG-680: the driver reads more out of a connection string than the one host that was checked:
                # further hosts to try, and paths of files on this server.
                raise ValueError("database sink: give host, port, database, user and password, not a dsn")
            connector = await open_connector("postgresql", ConnectorConfig(
                source_type=SourceType.POSTGRESQL,
                name="streaming_sink",
                host=self.config.get("host"),
                port=int(self.config.get("port", 5432)),
                database=self.config.get("database", "aura"),
                username=self.config.get("user", "postgres"),
                password=self.config.get("password", ""),
                **tls_settings(self.config),
            ), files_root=None, build=PostgreSQLConnector)
            if not await connector.connect():
                raise DatabaseError(f"database sink: cannot connect to PostgreSQL. {connector.connect_error}")
            self._conn = connector.pool
            await self._conn.execute(
                _PG_CREATE_TABLE.format(table=self._quoted_table)
            )
        self._running = True
        logger.info("Database sink started (connector=%s, table=%s)", self._connector_type, self._table)

    async def stop(self) -> None:
        self._running = False
        if self._conn and self._connector_type == "duckdb":
            self._conn.close()
            self._conn = None
        elif self._conn and self._connector_type == "postgresql":
            await self._conn.close()
            self._conn = None
        logger.info("Database sink stopped")

    async def emit_window(self, window: WindowState, pipeline_id: str) -> None:
        if not self._conn:
            logger.warning("Database sink not connected — skipping emit")
            return

        agg_json = json.dumps(window.aggregations, default=str)

        if self._connector_type == "duckdb":
            # BUG-085: same reasoning as start() -- conn.execute() blocks.
            await asyncio.to_thread(
                self._conn.execute,
                f'INSERT INTO {self._quoted_table} (pipeline_id, window_key, window_start, window_end, event_count, aggregations) '
                'VALUES (?, ?, ?, ?, ?, ?) '
                'ON CONFLICT (pipeline_id, window_key) DO UPDATE SET '
                'window_start = excluded.window_start, window_end = excluded.window_end, '
                'event_count = excluded.event_count, aggregations = excluded.aggregations, '
                'inserted_at = now()',
                [
                    pipeline_id,
                    window.window_key,
                    datetime.fromtimestamp(window.window_start, tz=timezone.utc) if isinstance(window.window_start, (int, float)) else window.window_start,
                    datetime.fromtimestamp(window.window_end, tz=timezone.utc) if isinstance(window.window_end, (int, float)) and window.window_end != float("inf") else None,
                    window.event_count,
                    agg_json,
                ],
            )
        elif self._connector_type == "postgresql":
            # BUG-681: UTC without its zone, because the columns are TIMESTAMP: asyncpg refuses a zoned value for them.
            ws_start = datetime.fromtimestamp(window.window_start, tz=timezone.utc).replace(tzinfo=None)
            ws_end = (
                datetime.fromtimestamp(window.window_end, tz=timezone.utc).replace(tzinfo=None)
                if window.window_end != float("inf")
                else None
            )
            await self._conn.execute(
                _PG_INSERT.format(table=self._quoted_table),
                pipeline_id,
                window.window_key,
                ws_start,
                ws_end,
                window.event_count,
                agg_json,
            )
        logger.debug("DB sink: wrote window %s for %s", window.window_key, pipeline_id)
