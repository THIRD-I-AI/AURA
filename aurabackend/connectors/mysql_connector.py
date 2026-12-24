"""
MySQL connector for AURA
"""

import asyncio
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

import aiomysql
from pymysql.constants import CLIENT, CR, FIELD_TYPE
from pymysql.converters import decoders

from connectors.sql_limit import with_row_limit  # noqa: E402
from shared.db_tls import build_ssl_context
from shared.sql_identifiers import quote_mysql_identifier  # BUG-546: not the ANSI "x" quoter

from .base import BaseConnector, ConnectorConfig, refused_query
from .connect_failure import CONNECT_TIMEOUT_S, why_connect_failed

logger = logging.getLogger("aura.connectors.mysql")

_request_authentication = aiomysql.Connection._request_authentication


async def _request_authentication_as_asked(self: aiomysql.Connection) -> None:
    # BUG-679: given an ssl context, aiomysql still logs in without encryption when the server's greeting offers
    # none. Nothing protects that greeting: anyone on the path can take the offer out of it.
    if self._ssl_context and not self.server_capabilities & CLIENT.SSL:
        raise aiomysql.OperationalError(CR.CR_SSL_CONNECTION_ERROR, "The server offers no encrypted connection")
    await _request_authentication(self)


aiomysql.Connection._request_authentication = _request_authentication_as_asked


class MySQLConnector(BaseConnector):
    """Connect to and profile MySQL databases"""

    def __init__(self, config: ConnectorConfig):
        super().__init__(config)
        self.pool: Optional[aiomysql.Pool] = None

    async def connect(self) -> bool:
        """Establish connection to MySQL"""
        ssl_ctx = await asyncio.to_thread(build_ssl_context, self.config)
        try:
            # Its own connect_timeout ends when the socket opens: a server that then says nothing holds it for ever.
            async with asyncio.timeout(CONNECT_TIMEOUT_S):
                self.pool = await aiomysql.create_pool(
                    ssl=ssl_ctx,
                    host=self.config.host or "localhost",
                    port=self.config.port or 3306,
                    user=self.config.username or "root",
                    password=self.config.password or "",
                    db=self.config.database or "mysql",
                    # BUG-687: for the session, because the driver takes several statements at once and a
                    # COMMIT among them would end a read-only transaction.
                    init_command="SET SESSION TRANSACTION READ ONLY",
                    conv={**decoders, FIELD_TYPE.BIT: lambda bits: int.from_bytes(bits, "big")},  # Java's booleans
                    minsize=1,
                    maxsize=10,
                )
            self._is_connected = True
            self.metadata.connected = True
            self.metadata.last_sync = datetime.now().isoformat()
            return True
        except Exception as e:
            logger.warning("MySQL connection failed: %r", e)
            self.connect_error = why_connect_failed(e, encrypted=ssl_ctx is not None)
            return False

    async def disconnect(self) -> bool:
        """Close MySQL connection"""
        try:
            if self.pool:
                self.pool.close()
                await self.pool.wait_closed()
            self._is_connected = False
            self.metadata.connected = False
            return True
        except Exception as e:
            logger.warning("MySQL disconnect failed: %s", e)
            return False

    async def list_tables(self) -> List[str]:
        """List all tables in the database"""
        if not self._is_connected or not self.pool:
            return []

        try:
            async with self.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = DATABASE()"
                    )
                    rows = await cur.fetchall()
                    tables = [row[0] for row in rows]
                    self.metadata.table_count = len(tables)
                    return tables
        except Exception as e:
            logger.warning("MySQL list_tables failed: %s", e)
            return []

    async def table_reference(self, table_name: str) -> str:
        return quote_mysql_identifier(table_name)

    async def get_table_schema(self, table_name: str) -> Dict[str, Any]:
        """Get schema for a MySQL table"""
        if not self._is_connected or not self.pool:
            return {}

        try:
            async with self.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        f"DESC {quote_mysql_identifier(table_name)}"
                    )
                    rows = await cur.fetchall()

                    schema = {
                        "table_name": table_name,
                        "columns": [
                            {
                                "name": row[0],
                                "type": row[1],
                                "nullable": row[2] == "YES",
                            }
                            for row in rows
                        ],
                    }
                    return schema
        except Exception as e:
            logger.warning("MySQL get_schema failed: %s", e)
            return {}

    async def sample_rows(
        self,
        table_name: str,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Get sample rows from a MySQL table"""
        if not self._is_connected or not self.pool:
            return []

        try:
            async with self.pool.acquire() as conn:
                async with conn.cursor(aiomysql.DictCursor) as cur:
                    await cur.execute(f"SELECT * FROM {quote_mysql_identifier(table_name)} LIMIT {limit}")
                    rows = await cur.fetchall()
                    return rows or []
        except Exception as e:
            logger.warning("MySQL sample_rows failed: %s", e)
            return []

    async def execute_query(
        self, query: str, limit: int = 1000, raise_errors: bool = False
    ) -> List[Dict[str, Any]]:
        """Execute SQL query against MySQL"""
        if not self._is_connected or not self.pool:
            return []

        try:
            async with self.pool.acquire() as conn:
                async with conn.cursor(aiomysql.DictCursor) as cur:
                    # Append LIMIT if not present
                    query = with_row_limit(query, limit)

                    await cur.execute(query)
                    rows = await cur.fetchall()
                    return rows or []
        except Exception as e:
            logger.warning("MySQL query failed: %s", e)
            if not raise_errors:
                return []
            if isinstance(e, aiomysql.MySQLError) and len(e.args) == 2 and not 2000 <= e.args[0] < 3000:
                raise refused_query(e.args[1]) from e  # 2000 to 2999 come from the driver, not the server
            raise

    async def profile_table(self, table_name: str) -> Dict[str, Any]:
        """Generate comprehensive profile for a MySQL table"""
        if not self._is_connected or not self.pool:
            return {}

        try:
            schema = await self.get_table_schema(table_name)
            samples = await self.sample_rows(table_name, limit=1000)

            # Count rows
            async with self.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(f"SELECT COUNT(*) FROM {quote_mysql_identifier(table_name)}")
                    row_count = (await cur.fetchone())[0]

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
                    "samples": [str(v) for v in col_values[:10]] if col_values else [],
                }

                # Add numeric stats if applicable
                if any(t in col_type.lower() for t in ("int", "decimal", "float", "double")):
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
            logger.warning("MySQL profiling failed: %s", e)
            return {}
