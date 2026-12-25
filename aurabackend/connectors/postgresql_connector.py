"""
PostgreSQL connector for AURA
"""

import json
import logging
import os
from datetime import datetime
from typing import Any, AsyncIterator, Dict, List, Optional

try:
    import asyncpg
except ImportError:  # pragma: no cover - exercised only when driver absent
    asyncpg = None

import asyncio

from connectors.sql_limit import with_row_limit  # noqa: E402
from shared.db_tls import build_ssl_context
from shared.exceptions import NotFoundError
from shared.sql_identifiers import quote_identifier

from .base import BaseConnector, ConnectorConfig, refused_query
from .connect_failure import CONNECT_TIMEOUT_S, why_connect_failed

logger = logging.getLogger("aura.connectors.postgresql")

# BUG-693: every table this user may read, not only those of the schema "public". One that its plain name does not
# reach is listed with its schema in front.
_TABLES = """
    SELECT c.oid, n.nspname::text AS schema, c.relname::text AS name, pg_table_is_visible(c.oid) AS visible,
           CASE WHEN pg_table_is_visible(c.oid) THEN c.relname::text ELSE n.nspname || '.' || c.relname END AS listed
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
      AND has_schema_privilege(n.oid, 'USAGE') AND has_any_column_privilege(c.oid, 'SELECT')
"""


class PostgreSQLConnector(BaseConnector):
    """Connect to and profile PostgreSQL databases"""

    def __init__(self, config: ConnectorConfig):
        super().__init__(config)
        self.pool: "Optional[asyncpg.pool.Pool]" = None

    async def connect(self) -> bool:
        """Establish connection to PostgreSQL"""
        if asyncpg is None:
            raise RuntimeError(
                "PostgreSQL connector requires the 'asyncpg' driver, which is "
                "not installed. Install it with: pip install asyncpg"
            )
        ssl_ctx = await asyncio.to_thread(build_ssl_context, self.config)
        try:
            self.pool = await asyncpg.create_pool(
                timeout=CONNECT_TIMEOUT_S,
                ssl=ssl_ctx,
                user=self.config.username or "postgres",
                password=self.config.password or "",
                database=self.config.database or "postgres",
                host=self.config.host or "localhost",
                port=self.config.port or 5432,
                min_size=1,
                max_size=int(os.getenv("DB_POOL_SIZE", "10")),
            )
            self._is_connected = True
            self.metadata.connected = True
            self.metadata.last_sync = datetime.now().isoformat()
            return True
        except Exception as e:
            logger.warning("PostgreSQL connection failed: %r", e)
            self.connect_error = why_connect_failed(e, encrypted=ssl_ctx is not None)
            return False

    async def disconnect(self) -> bool:
        """Close PostgreSQL connection"""
        try:
            if self.pool:
                await self.pool.close()
            self._is_connected = False
            self.metadata.connected = False
            return True
        except Exception as e:
            logger.warning("PostgreSQL disconnect failed: %s", e)
            return False

    async def list_tables(self) -> List[str]:
        """List all tables in the database"""
        if not self._is_connected or not self.pool:
            return []

        try:
            async with self.pool.acquire() as conn:
                rows = await conn.fetch(f"{_TABLES} ORDER BY visible DESC, listed")
                tables = [row["listed"] for row in rows]
                self.metadata.table_count = len(tables)
                return tables
        except Exception as e:
            logger.warning("PostgreSQL list_tables failed: %s", e)
            return []

    async def _find_table(self, table_name: str) -> "asyncpg.Record":
        async with self.pool.acquire() as conn:
            found = await conn.fetchrow(
                f"SELECT * FROM ({_TABLES}) t WHERE $1 IN (listed, schema || '.' || name) ORDER BY visible DESC LIMIT 1",
                table_name,
            )
        if found is None:
            raise NotFoundError("Readable table", table_name)
        return found

    async def table_reference(self, table_name: str) -> str:
        found = await self._find_table(table_name)
        return f"{quote_identifier(found['schema'])}.{quote_identifier(found['name'])}"

    async def get_table_schema(self, table_name: str) -> Dict[str, Any]:
        """Get schema for a PostgreSQL table"""
        if not self._is_connected or not self.pool:
            return {}

        try:
            found = await self._find_table(table_name)
            async with self.pool.acquire() as conn:
                # information_schema leaves out materialized views. Its type names stay for all else: UASR has them
                # stored, and reads another name as a changed type.
                rows = await conn.fetch(
                    """
                    SELECT a.attname AS column_name, COALESCE(i.data_type, format_type(a.atttypid, NULL)) AS data_type,
                           COALESCE(i.is_nullable, 'YES') AS is_nullable
                    FROM pg_attribute a LEFT JOIN information_schema.columns i
                      ON i.table_schema = $2 AND i.table_name = $3 AND i.column_name = a.attname
                    WHERE a.attrelid = $1 AND a.attnum > 0 AND NOT a.attisdropped
                    ORDER BY a.attnum
                    """,
                    found["oid"], found["schema"], found["name"],
                )

                schema = {
                    "table_name": table_name,
                    "columns": [
                        {
                            "name": row["column_name"],
                            "type": row["data_type"],
                            "nullable": row["is_nullable"] == "YES",
                        }
                        for row in rows
                    ],
                }
                return schema
        except Exception as e:
            logger.warning("PostgreSQL get_schema failed: %s", e)
            return {}

    async def sample_rows(
        self,
        table_name: str,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Get sample rows from a PostgreSQL table"""
        if not self._is_connected or not self.pool:
            return []

        try:
            reference = await self.table_reference(table_name)
            async with self.pool.acquire() as conn:
                rows = await conn.fetch(f"SELECT * FROM {reference} LIMIT {limit}")
                return [dict(row) for row in rows]
        except Exception as e:
            logger.warning("PostgreSQL sample_rows failed: %s", e)
            return []

    async def execute_query(
        self, query: str, limit: int = 1000, raise_errors: bool = False
    ) -> List[Dict[str, Any]]:
        """Execute SQL query against PostgreSQL"""
        if not self._is_connected or not self.pool:
            return []

        try:
            async with self.pool.acquire() as conn:
                # Append LIMIT if not present
                query = with_row_limit(query, limit)

                # BUG-687: a WITH clause can delete rows and return them, so SELECT in front proves nothing.
                async with conn.transaction(readonly=True):
                    rows = await conn.fetch(query)
                return [dict(row) for row in rows]
        except Exception as e:
            logger.warning("PostgreSQL query failed: %s", e)
            if not raise_errors:
                return []
            if isinstance(e, asyncpg.PostgresError):
                raise refused_query(e) from e
            raise

    async def stream_query(
        self, query: str, batch_size: int, max_rows: int
    ) -> AsyncIterator[List[Dict[str, Any]]]:
        """Yield the rows of one statement in lists of at most ``batch_size``.

        BUG-469: bulk readers used to page with separate LIMIT/OFFSET statements and
        no ORDER BY, so each page could see a different scan order and rows were
        duplicated or skipped. One server-side cursor inside a REPEATABLE READ,
        read-only transaction reads a single consistent snapshot while holding only
        one batch in memory. Stops after ``max_rows`` rows. Errors propagate.
        """
        if not self._is_connected or not self.pool:
            return
        try:
            async with self.pool.acquire() as conn:
                async with conn.transaction(isolation="repeatable_read", readonly=True):
                    cursor = await conn.cursor(query)
                    remaining = max_rows
                    while remaining > 0:
                        rows = await cursor.fetch(min(batch_size, remaining))
                        if not rows:
                            break
                        remaining -= len(rows)
                        yield [dict(row) for row in rows]
        except asyncpg.PostgresError as e:
            raise refused_query(e) from e

    async def profile_table(self, table_name: str) -> Dict[str, Any]:
        """Generate comprehensive profile for a PostgreSQL table"""
        if not self._is_connected or not self.pool:
            return {}

        try:
            reference = await self.table_reference(table_name)
            schema = await self.get_table_schema(table_name)
            samples = await self.sample_rows(table_name, limit=1000)

            # Count rows
            async with self.pool.acquire() as conn:
                row_count = await conn.fetchval(f"SELECT COUNT(*) FROM {reference}")

            # Profile each column
            columns_profile = {}
            for col in schema.get("columns", []):
                col_name = col["name"]
                col_type = col["type"]

                # Extract numeric values
                col_values = [s.get(col_name) for s in samples if s.get(col_name) is not None]

                columns_profile[col_name] = {
                    "data_type": col_type,
                    "non_null": len(col_values),
                    "nulls": len(samples) - len(col_values),
                    "distinct": len(set(str(v) for v in col_values)),
                    "samples": col_values[:10] if col_values else [],
                }

                # Add numeric stats if applicable
                if col_type in ("integer", "bigint", "decimal", "numeric", "real", "double precision"):
                    try:
                        numeric_values = [float(v) for v in col_values if v is not None]
                        if numeric_values:
                            columns_profile[col_name]["min"] = min(numeric_values)
                            columns_profile[col_name]["max"] = max(numeric_values)
                            columns_profile[col_name]["mean"] = sum(numeric_values) / len(numeric_values)
                    except (ValueError, TypeError):
                        pass

            return {
                "table_name": table_name,
                "rows": row_count,
                "columns": len(schema.get("columns", [])),
                "columns_profile": columns_profile,
            }
        except Exception as e:
            logger.warning("PostgreSQL profiling failed: %s", e)
            return {}
