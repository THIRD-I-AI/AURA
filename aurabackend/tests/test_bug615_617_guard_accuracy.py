"""BUG-615/616/617: three accuracy defects of the BUG-599 parser-based expression guard, found by
the independent adversarial review of #820.

615  ``which_secret`` (a table function that names the secret covering a path) was not blocked.
616  An ordinary table whose name merely looks like a blocked function (``read_events``,
     ``duckdb_databases_backup``, ``mysql_orders``) was refused as an "introspection catalog";
     only the catalog's own zero-argument table functions are.
617  A PIVOT statement without an IN list was refused as "not a single read-only query": DuckDB
     expands it into several statements, which ``json_serialize_sql`` will not read. The old
     keyword guard let it through and it runs fine on a locked connection. It is now read
     through a parse-only copy that carries a dummy IN list, so the same checks apply."""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import shared.sql_expression_guard as guard  # noqa: E402
from shared.sql_expression_guard import validate_sql_expression  # noqa: E402

# ── BUG-615 ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("expr", [
    "SELECT * FROM which_secret('s3://bucket/key', 's3')",
    "SELECT * FROM \"WHICH_SECRET\"('s3://bucket/key', 's3')",
    "SELECT (SELECT count(*) FROM which_secret('s3://b/k', 's3')) AS n",
])
def test_the_secret_lookup_is_refused(expr):
    with pytest.raises(ValueError):
        validate_sql_expression(expr)


# ── BUG-616 ─────────────────────────────────────────────────────────────────────────────

ORDINARY_TABLES = [
    "read_events", "duckdb_databases_backup", "pragma_report", "mysql_orders", "postgres_users",
    "delta_sales", "iceberg_orders", "parquet_stats", "sqlite_sequence_copy",
]


@pytest.mark.parametrize("name", ORDINARY_TABLES)
def test_an_ordinary_table_named_like_a_blocked_function_is_allowed(name):
    validate_sql_expression(f"SELECT * FROM {name}")
    validate_sql_expression(f"WITH {name}_x AS (SELECT 1 AS a) SELECT a FROM {name}_x")


@pytest.mark.parametrize("name", [
    "duckdb_databases", "duckdb_settings", "duckdb_tables", "duckdb_secrets", "duckdb_extensions",
    "pragma_database_list", "pragma_version", "DUCKDB_TABLES",
])
def test_a_real_introspection_catalog_without_parentheses_is_still_refused(name):
    with pytest.raises(ValueError):
        validate_sql_expression(f"SELECT * FROM {name}")


@pytest.mark.parametrize("expr", [
    "SELECT * FROM '/etc/x.csv'",
    'SELECT * FROM "data.parquet"',
    "SELECT * FROM 'C:/data/x.csv'",
])
def test_a_file_path_used_as_a_table_is_still_refused(expr):
    with pytest.raises(ValueError):
        validate_sql_expression(expr)


def test_if_the_catalog_cannot_be_listed_the_broad_pattern_still_decides(monkeypatch):
    """Fail closed: with no exact list, a name that looks like a blocked function is refused."""
    monkeypatch.setattr(guard, "_introspection_table_names", lambda: None)
    for name in ("duckdb_databases", "duckdb_databases_backup", "pragma_database_list"):
        with pytest.raises(ValueError):
            validate_sql_expression(f"SELECT * FROM {name}")
    validate_sql_expression("SELECT * FROM orders")


# ── BUG-617 ─────────────────────────────────────────────────────────────────────────────

PIVOT_ALLOWED = [
    "PIVOT {{prev}} ON region USING SUM(amount)",
    "PIVOT {{prev}} ON region IN ('a','b') USING SUM(amount)",
    "PIVOT {{prev}} ON region, year USING SUM(amount) GROUP BY country",
    "PIVOT {{prev}} ON region IN ('a','b'), year USING SUM(amount)",
    "PIVOT (SELECT * FROM {{prev}} WHERE amount > 0) ON region USING SUM(amount)",
    "PIVOT (SELECT * FROM a JOIN b ON a.k = b.k) ON x USING sum(y)",
    "PIVOT (SELECT 'a, USING (' AS s, 1 AS n FROM {{prev}}) ON s USING count(*)",
    "PIVOT {{prev}} ON region USING SUM(amount) ORDER BY 1 LIMIT 5",
    "PIVOT {{prev}} ON region",
    "pivot {{prev}} on region using sum(amount)",
    "UNPIVOT {{prev}} ON a, b INTO NAME k VALUE v",
]


@pytest.mark.parametrize("expr", PIVOT_ALLOWED)
def test_a_pivot_statement_is_allowed(expr):
    validate_sql_expression(expr)


PIVOT_REFUSED = [
    "PIVOT (SELECT * FROM \"read_text\"('/etc/passwd')) ON x USING sum(y)",
    "PIVOT (SELECT * FROM read_csv('/x.csv')) ON x USING sum(y)",
    "PIVOT (SELECT * FROM query('SELECT 1')) ON x USING sum(y)",
    "PIVOT (SELECT * FROM QUERY ('SELECT 1')) ON x USING sum(y)",
    "PIVOT (SELECT * FROM enable_logging(storage='file')) ON x USING sum(y)",
    "PIVOT (SELECT * FROM duckdb_databases) ON a USING sum(b)",
    "PIVOT (SELECT * FROM duckdb_settings()) ON a USING sum(b)",
    "PIVOT '/etc/x.csv' ON a USING sum(b)",
    'PIVOT "/etc/x.csv" ON a USING sum(b)',
    "PIVOT {{prev}} ON region USING getenv('HOME')",
    "PIVOT {{prev}} ON region USING which_secret('x')",
    "PIVOT {{prev}} ON region USING sum(b) FILTER (WHERE x IN (SELECT * FROM duckdb_tables))",
    "PIVOT {{prev}} ON (SELECT getenv('X')) USING sum(b)",
    "PIVOT {{prev}} ON region USING sum(b) GROUP BY (SELECT getenv('X'))",
    "PIVOT t ON a USING sum(b); DROP TABLE t",
    "PIVOT t ON a USING sum(b) -- c",
]


@pytest.mark.parametrize("expr", PIVOT_REFUSED)
def test_a_pivot_statement_gets_every_check_a_select_gets(expr):
    with pytest.raises(ValueError):
        validate_sql_expression(expr)


@pytest.mark.parametrize("sql, inserts", [
    ("PIVOT t ON a USING sum(b)", 1),
    ("PIVOT t ON a, b USING sum(c)", 2),
    ("PIVOT t ON a IN ('x'), b USING sum(c)", 1),
    ("PIVOT t ON a", 1),
    ("PIVOT (SELECT * FROM a JOIN b ON a.k = b.k) ON x USING sum(y)", 1),
    ("PIVOT (SELECT 'ON a, b USING' AS s FROM t) ON s USING sum(y)", 1),
])
def test_the_probe_adds_a_value_list_to_each_on_column_that_has_none(sql, inserts):
    probe = guard._pivot_with_probe_values(sql)
    assert probe is not None and probe.count("IN ('__aura_probe')") == inserts
    # it only grows: taking the inserted lists back out restores the original text exactly
    assert probe.replace(" IN ('__aura_probe') ", "") == sql


@pytest.mark.parametrize("sql", ["PIVOT t ON a IN ('x') USING sum(b)", "SELECT 1", ""])
def test_the_probe_leaves_a_statement_that_needs_none_alone(sql):
    assert guard._pivot_with_probe_values(sql) is None


def test_a_custom_sql_step_with_a_pivot_statement_builds_and_runs_on_a_locked_connection():
    """The regression the review found, end to end: the engine's step builder accepts the
    statement, and the SQL it builds runs on a connection locked down the way the engine's are."""
    from pipeline.engine import PipelineEngine
    from pipeline.models import ProcessingStep, StepType
    from shared.duckdb_factory import lock_down_connection, new_connection

    step = ProcessingStep(type=StepType.CUSTOM_SQL,
                          config={"expression": "PIVOT {{prev}} ON region USING SUM(amount)"})
    sql = PipelineEngine()._step_to_sql(None, step, "source_data", {})
    con = new_connection()
    try:
        con.execute("CREATE TABLE source_data AS SELECT * FROM (VALUES ('a', 1), ('a', 2), ('b', 3)) t(region, amount)")
        lock_down_connection(con)
        assert con.execute(sql).fetchall() == [(3, 3)]
    finally:
        con.close()


# ── PIVOT with non-ASCII text (review finding: the probe crashed instead of refusing) ─────────

NON_ASCII_PIVOT_ALLOWED = [
    'PIVOT {{prev}} ON "région" USING SUM(amount)',
    "PIVOT (SELECT '中文' AS ville, 1 AS n FROM {{prev}}) ON ville USING count(*)",
    "PIVOT (SELECT '\U0001F600' AS e, region, amount FROM {{prev}}) ON region USING SUM(amount)",
    'PIVOT {{prev}} ON "région", year USING SUM(amount) GROUP BY pays',
]


@pytest.mark.parametrize("expr", NON_ASCII_PIVOT_ALLOWED)
def test_a_pivot_statement_with_non_ascii_text_is_allowed(expr):
    validate_sql_expression(expr)


NON_ASCII_PIVOT_REFUSED = [
    "PIVOT (SELECT 'é' AS s FROM read_csv('/x.csv')) ON s USING count(*)",
    "PIVOT (SELECT '中' AS s FROM \"read_text\"('/etc/passwd')) ON s USING count(*)",
    "PIVOT (SELECT '\U0001F600' AS s FROM query('SELECT 1')) ON s USING count(*)",
    "PIVOT (SELECT 1 AS \"ü\" FROM duckdb_databases) ON \"ü\" USING count(*)",
    "PIVOT '/etc/é.csv' ON a USING sum(b)",
]


@pytest.mark.parametrize("expr", NON_ASCII_PIVOT_REFUSED)
def test_non_ascii_text_cannot_hide_a_blocked_call_in_a_pivot_statement(expr):
    with pytest.raises(ValueError):
        validate_sql_expression(expr)


@pytest.mark.parametrize("expr", NON_ASCII_PIVOT_ALLOWED + NON_ASCII_PIVOT_REFUSED + [
    "PIVOT \ud800 ON a USING sum(b)",
    "PIVOT t ON a USING sum(b) é",
])
def test_validate_sql_expression_only_ever_raises_value_error(expr):
    """Its contract: a ValueError or nothing. Callers such as the causal service catch only that."""
    try:
        validate_sql_expression(expr)
    except ValueError:
        pass


def test_the_probe_with_non_ascii_text_only_grows_by_the_value_lists():
    sql = "PIVOT (SELECT 'é中' AS s, \"ü\" FROM t) ON s, \"ü\" USING count(*)"
    probe = guard._pivot_with_probe_values(sql)
    assert probe is not None and probe.count("IN ('__aura_probe')") == 2
    assert probe.replace(" IN ('__aura_probe') ", "") == sql


# ── profiling (BUG-620): the instrumentation functions are refused with the logging ones ─────────

PROFILING = [
    "CALL enable_profiling(format='json', save_location='/tmp/p.json')",
    "SELECT * FROM enable_profiling(format='json', save_location='/tmp/p.json')",
    "CALL disable_profiling()",
    "SELECT * FROM \"ENABLE_PROFILING\"()",
    "/* café */ CALL enable_profiling(format='json')",
    "SELECT '中'; CALL disable_profiling()",
]


@pytest.mark.parametrize("sql", PROFILING)
def test_the_profiling_functions_are_refused(sql):
    from shared.sql_expression_guard import reject_logging_sql

    with pytest.raises(ValueError):
        reject_logging_sql(sql)


@pytest.mark.parametrize("expr", [
    "SELECT * FROM enable_profiling(format='json', save_location='/tmp/p.json')",
    "SELECT (SELECT count(*) FROM disable_profiling()) AS n",
])
def test_the_expression_guard_refuses_the_profiling_functions_too(expr):
    with pytest.raises(ValueError):
        validate_sql_expression(expr)


def test_sql_that_only_mentions_profiling_still_passes():
    from shared.sql_expression_guard import reject_logging_sql

    reject_logging_sql("SELECT enable_profiling, profiling_mode FROM settings")
    reject_logging_sql("SELECT 'enable_profiling' AS note")
