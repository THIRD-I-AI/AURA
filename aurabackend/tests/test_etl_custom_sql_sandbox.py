"""
BUG-053 -- ETL's `custom_sql` transform step spliced caller-supplied SQL
verbatim into the pipeline's DuckDB query, and the shared DuckDB
connection factory (shared/duckdb_factory.py) applies no
enable_external_access restriction. Since this is the SAME connection
used to load the tenant-sandboxed source file and write the sink, it
can't simply be locked down without breaking those legitimate uses --
so a `custom_sql` transform could read arbitrary local files (other
tenants' uploads, host config/secrets) or, with httpfs/S3 configured,
reach the network, completely bypassing the per-tenant sandboxing
enforced for the source file just a few lines above.

Fixed: `_validate_custom_sql` blocks the concrete DuckDB table-functions
and statements that read files, attach other databases, or reach the
network. A transform only ever needs to compute over the table it
receives via `{{input}}` -- it never legitimately needs any of these.
"""
from __future__ import annotations

import os
import sys

import duckdb
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline.engine import PipelineEngine  # noqa: E402
from pipeline.models import ProcessingStep  # noqa: E402
from shared.sql_expression_guard import validate_sql_expression as _validate_custom_sql  # noqa: E402


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_csv_auto('/etc/passwd')",
        "SELECT * FROM read_csv('C:/Users/other_tenant/secret.csv')",
        "SELECT * FROM read_parquet('s3://bucket/other-tenant-data.parquet')",
        "SELECT * FROM read_json_auto('http://169.254.169.254/latest/meta-data/')",
        "ATTACH 'other.duckdb' AS other; SELECT * FROM other.secrets",
        "COPY {{input}} TO '/tmp/exfil.csv'",
        "PRAGMA database_list",
        "INSTALL httpfs; LOAD httpfs; SELECT * FROM read_csv('s3://x')",
        "SELECT * FROM 'https://evil.example.com/data.csv'",
        # BUG-114: DuckDB's replacement-scan syntax -- a bare string literal
        # used directly as a table reference, with no read_csv/ATTACH/etc.
        # keyword and no "://" to trip the other two checks.
        "SELECT * FROM '/etc/passwd'",
        "(SELECT column0 FROM '/etc/hostname' LIMIT 1)",
        "SELECT (SELECT secret_col FROM 'C:/other_tenant/upload.csv') AS leaked",
        "SELECT * FROM {{input}} JOIN 'other_tenant.csv' ON 1=1",
    ],
)
def test_validate_custom_sql_rejects_file_and_network_access(sql):
    with pytest.raises(ValueError):
        _validate_custom_sql(sql)


def test_validate_custom_sql_allows_double_quoted_identifiers():
    """A double-quoted table/column reference is a legitimate identifier,
    not a file-scan string literal -- must not be rejected (BUG-114)."""
    _validate_custom_sql("SELECT * FROM \"MyTable\" WHERE score > 50")


def test_validate_custom_sql_allows_plain_computation():
    """The legitimate case -- a transform computing over the already-
    loaded table -- must not be rejected."""
    _validate_custom_sql("SELECT *, score * 2 AS doubled FROM {{input}} WHERE score > 50")
    _validate_custom_sql("SELECT name, COUNT(*) FROM {{input}} GROUP BY name")


def test_build_transform_sql_rejects_malicious_custom_sql_step():
    """End-to-end through build_select, the function ETL execute
    actually calls -- proves the check is wired in, not just defined."""
    steps = [
        ProcessingStep(
            id="s1", type="custom_sql",
            config={"sql": "SELECT * FROM read_csv_auto('/etc/passwd')"},
        )
    ]
    with pytest.raises(ValueError):
        PipelineEngine().build_select(None, "source_data", steps)[0]


def test_build_transform_sql_allows_benign_custom_sql_step():
    steps = [
        ProcessingStep(
            id="s1", type="custom_sql",
            config={"sql": "SELECT * FROM {{input}} WHERE 1=1"},
        )
    ]
    sql = PipelineEngine().build_select(None, "source_data", steps)[0]
    assert "read_csv" not in sql.lower()
    assert "source_data" in sql


# ── BUG-120 -- add_column/filter steps never called the guard at all ──────


def test_build_transform_sql_rejects_malicious_add_column_step():
    """The add_column step's `expression` reached the DuckDB CTE chain
    verbatim with no guard call -- the exact vector BUG-053/082/083 closed
    for custom_sql, left wide open here."""
    steps = [
        ProcessingStep(
            id="s1", type="add_column",
            config={"name": "leaked", "expression": "(SELECT column0 FROM read_csv_auto('/etc/passwd'))"},
        )
    ]
    with pytest.raises(ValueError):
        PipelineEngine().build_select(None, "source_data", steps)[0]


def test_build_transform_sql_rejects_malicious_filter_step():
    """The filter step's `condition` reached `WHERE {condition}` verbatim
    with no guard call."""
    steps = [
        ProcessingStep(
            id="s1", type="filter",
            config={"condition": "1=1) UNION SELECT * FROM read_csv_auto('/etc/passwd') --"},
        )
    ]
    with pytest.raises(ValueError):
        PipelineEngine().build_select(None, "source_data", steps)[0]


def test_build_transform_sql_allows_benign_add_column_step():
    steps = [
        ProcessingStep(
            id="s1", type="add_column",
            config={"name": "doubled", "expression": "score * 2"},
        )
    ]
    conn = duckdb.connect(":memory:")
    conn.execute("CREATE TABLE source_data AS SELECT 21 AS score")
    sql = PipelineEngine().build_select(conn, "source_data", steps)[0]
    assert conn.execute(sql).fetchall() == [(21, 42)]


def test_build_transform_sql_allows_benign_filter_step():
    steps = [
        ProcessingStep(
            id="s1", type="filter",
            config={"condition": "score > 50"},
        )
    ]
    sql = PipelineEngine().build_select(None, "source_data", steps)[0]
    assert "read_csv" not in sql.lower()
    assert "score > 50" in sql
