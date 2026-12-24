"""
BigQuery connector for AURA
"""

import asyncio
import json
import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional

from google.cloud import bigquery
from google.oauth2 import service_account

from connectors.sql_limit import with_row_limit

from .base import BaseConnector, ConnectorConfig

logger = logging.getLogger("aura.connectors.bigquery")

# BUG-198: project / dataset / table names are spliced into backtick-quoted SQL, and a backtick
# cannot be escaped inside one, so each part is validated against a strict character set instead.
_PROJECT_RE = re.compile(r"^[A-Za-z0-9_\-:.]{1,128}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]{1,1024}$")


def build_table_ref(project: Optional[str], dataset: Optional[str], table: str) -> str:
    """``project.dataset.table`` with every part validated; raises ValueError otherwise."""
    if not project or not _PROJECT_RE.match(str(project)):
        raise ValueError("Invalid BigQuery project id")
    if not dataset or not _NAME_RE.match(str(dataset)):
        raise ValueError("Invalid BigQuery dataset name")
    if not table or not _NAME_RE.match(str(table)):
        raise ValueError("Invalid BigQuery table name")
    return f"{project}.{dataset}.{table}"


class BigQueryConnector(BaseConnector):
    """Connect to and profile Google BigQuery

    BUG-339: the google-cloud-bigquery client is synchronous (HTTP round trips, and
    ``.result()`` blocks until the job finishes). Every call to it runs through
    ``asyncio.to_thread``: called directly, a schema load over a 50-table dataset --
    one list call plus a get_table, a sample query and a COUNT per table -- held the
    gateway's only event loop for the whole time.
    """

    def _query_rows(self, sql: str) -> List[Dict[str, Any]]:
        return [dict(row.items()) for row in self.client.query(sql).result()]

    def __init__(self, config: ConnectorConfig):
        super().__init__(config)
        self.client: Optional[bigquery.Client] = None
        self.project_id: Optional[str] = None

    async def connect(self) -> bool:
        """Establish connection to BigQuery"""
        try:
            if self.config.credentials_json:
                # Load credentials from JSON
                credentials = service_account.Credentials.from_service_account_info(
                    self.config.credentials_json
                )
                # An explicit project (BUG-201: stored as a connector setting) wins over
                # the one baked into the key; otherwise fall back to the key's project.
                self.project_id = (self.config.extra_params or {}).get("project_id") or credentials.project_id
                self.client = bigquery.Client(credentials=credentials, project=self.project_id)
            else:
                # Use default credentials from environment
                self.client = bigquery.Client(project=self.config.database)
                self.project_id = self.config.database

            self._is_connected = True
            self.metadata.connected = True
            self.metadata.last_sync = datetime.now().isoformat()
            return True
        except Exception as e:
            logger.warning("BigQuery connection failed: %s", e)
            return False

    async def disconnect(self) -> bool:
        """Close BigQuery connection"""
        try:
            if self.client:
                self.client.close()
            self._is_connected = False
            self.metadata.connected = False
            return True
        except Exception as e:
            logger.warning("BigQuery disconnect failed: %s", e)
            return False

    async def list_tables(self) -> List[str]:
        """List all tables in BigQuery dataset"""
        if not self._is_connected or not self.client:
            return []

        try:
            dataset_ref = self.client.dataset(self.config.database or "")
            tables = await asyncio.to_thread(lambda: list(self.client.list_tables(dataset_ref)))
            table_list = [table.table_id for table in tables]
            self.metadata.table_count = len(table_list)
            return table_list
        except Exception as e:
            logger.warning("BigQuery list_tables failed: %s", e)
            return []

    async def table_reference(self, table_name: str) -> str:
        return f"`{build_table_ref(self.project_id, self.config.database, table_name)}`"

    async def get_table_schema(self, table_name: str) -> Dict[str, Any]:
        """Get schema for a BigQuery table"""
        if not self._is_connected or not self.client:
            return {}

        try:
            table_id = build_table_ref(self.project_id, self.config.database, table_name)
            table = await asyncio.to_thread(self.client.get_table, table_id)

            schema = {
                "table_name": table_name,
                "columns": [
                    {
                        "name": field.name,
                        "type": field.field_type,
                        "nullable": field.mode != "REQUIRED",
                    }
                    for field in table.schema
                ],
            }
            return schema
        except Exception as e:
            logger.warning("BigQuery get_schema failed: %s", e)
            return {}

    async def sample_rows(
        self,
        table_name: str,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Get sample rows from a BigQuery table"""
        if not self._is_connected or not self.client:
            return []

        try:
            table_id = build_table_ref(self.project_id, self.config.database, table_name)

            query = f"SELECT * FROM `{table_id}` LIMIT {int(limit)}"
            return await asyncio.to_thread(self._query_rows, query)
        except Exception as e:
            logger.warning("BigQuery sample_rows failed: %s", e)
            return []

    async def execute_query(
        self, query: str, limit: int = 1000, raise_errors: bool = False
    ) -> List[Dict[str, Any]]:
        """Execute SQL query against BigQuery"""
        if not self._is_connected or not self.client:
            return []

        try:
            # BUG-440: the cap was skipped whenever the text contained "limit" anywhere
            # (a credit_limit column, a comment, a subquery), and nothing else bounded
            # the result.
            query = with_row_limit(query, limit)
            return await asyncio.to_thread(self._query_rows, query)
        except Exception as e:
            logger.warning("BigQuery query failed: %s", e)
            if raise_errors:
                raise
            return []

    async def profile_table(self, table_name: str) -> Dict[str, Any]:
        """Generate comprehensive profile for a BigQuery table"""
        if not self._is_connected or not self.client:
            return {}

        try:
            schema = await self.get_table_schema(table_name)
            samples = await self.sample_rows(table_name, limit=1000)

            # Get row count
            table_id = build_table_ref(self.project_id, self.config.database, table_name)

            count_query = f"SELECT COUNT(*) as cnt FROM `{table_id}`"
            count_rows = await asyncio.to_thread(self._query_rows, count_query)
            row_count = next(iter(count_rows[0].values())) if count_rows else 0

            # Profile each column
            columns_profile = {}
            for col in schema.get("columns", []):
                col_name = col["name"]
                col_type = col["type"]

                # Extract values
                col_values = [s.get(col_name) for s in samples if s.get(col_name) is not None]

                columns_profile[col_name] = {
                    "data_type": col_type,
                    "non_null": len(col_values),
                    "nulls": len(samples) - len(col_values),
                    "distinct": len(set(str(v) for v in col_values)),
                    "samples": [str(v) for v in col_values[:10]] if col_values else [],
                }

                # Add numeric stats if applicable
                if col_type in ("INTEGER", "INT64", "FLOAT", "FLOAT64", "NUMERIC", "BIGNUMERIC"):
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
            logger.warning("BigQuery profiling failed: %s", e)
            return {}
