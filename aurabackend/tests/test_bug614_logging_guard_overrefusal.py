"""BUG-614: the raw-text logging guard refused any SQL that merely mentioned a logging SETTING
(logging_level, logging_storage, logging_mode) or the duckdb_logs table, so a tenant analysing its
own application logs could not select a column called logging_level.

Those names are inert on a locked connection: every SET, RESET and PRAGMA of a logging setting is
refused by DuckDB's own configuration lock and leaves the connection healthy. Only the three
functions that start, stop or truncate logging -- the ones BUG-598 is about -- can brick it, and
those stay refused. The safety half runs in a SUBPROCESS and ends each child on a failed statement
(the odd count that aborts a poisoned connection): if a DuckDB upgrade ever let a setting through
the lock, the child would abort or the statement would succeed, and this file would say so."""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from safety import SQLSafetyValidator  # noqa: E402
from shared.sql_expression_guard import reject_logging_sql  # noqa: E402

LOG_ANALYSIS = [
    "SELECT logging_level, count(*) AS n FROM app_logs GROUP BY logging_level",
    "SELECT logging_storage FROM cfg",
    "SELECT * FROM events WHERE logging_mode = 'verbose'",
    "SELECT * FROM duckdb_logs",
    "SELECT 'logging_level' AS setting_name",
]

STILL_REFUSED = [
    "SELECT * FROM enable_logging(storage='file', storage_path='/tmp/x')",
    "CALL enable_logging(storage='file', storage_path='/tmp/x')",
    "SELECT * FROM disable_logging()",
    "SELECT * FROM truncate_duckdb_logs()",
    "SELECT * FROM query('SELECT * FROM enable_' || 'logging(storage=''file'', storage_path=''/tmp/x'')')",
]


@pytest.mark.parametrize("sql", LOG_ANALYSIS)
def test_sql_that_only_mentions_a_logging_setting_or_the_log_table_is_not_refused(sql):
    reject_logging_sql(sql)


def test_the_validator_lets_a_log_analysis_query_through():
    assert SQLSafetyValidator().validate(LOG_ANALYSIS[0]).is_valid


@pytest.mark.parametrize("sql", STILL_REFUSED)
def test_the_functions_that_can_brick_a_connection_are_still_refused(sql):
    with pytest.raises(ValueError):
        reject_logging_sql(sql)
    assert not SQLSafetyValidator().validate(sql).is_valid


# What DuckDB does with each setting-style statement on a connection locked down the way every
# route locks it. ERR: refused by the configuration lock. OK: a harmless read.
INERT = {
    "SET enable_logging = true": "ERR",
    "SET enable_logging = false": "ERR",
    "PRAGMA enable_logging": "ERR",
    "PRAGMA enable_logging = true": "ERR",
    "SET logging_storage = 'file'": "ERR",
    "SET logging_storage = 'memory'": "ERR",
    "SET logging_level = 'debug'": "ERR",
    "SET logging_mode = 'ENABLE_SELECTED'": "ERR",
    "SET GLOBAL logging_storage = 'file'": "ERR",
    "RESET logging_storage": "ERR",
    "SELECT * FROM duckdb_logs": "OK",
    "SELECT current_setting('logging_level')": "OK",
}

_CHILD = r'''
import os, sys
for _p in reversed([p for p in os.environ["BUG614_SYS_PATH"].split(os.pathsep) if p]):
    sys.path.insert(0, _p)
from shared.duckdb_factory import lock_down_connection, new_connection

con = new_connection()
lock_down_connection(con)
try:
    con.execute(sys.stdin.read()).fetchall()
    print("OK")
except Exception as exc:
    print("ERR", str(exc).replace(chr(10), " ")[:120])
print("healthy", con.execute("SELECT 41 + 1").fetchone()[0])
con.close()
print("closed")
'''


@pytest.mark.parametrize("sql", list(INERT), ids=list(INERT))
def test_a_logging_setting_is_refused_by_the_configuration_lock_and_cannot_brick_the_connection(sql):
    env = dict(os.environ)
    env["BUG614_SYS_PATH"] = os.pathsep.join(
        [os.path.dirname(os.path.dirname(os.path.abspath(__file__)))] + sys.path)
    child = subprocess.run([sys.executable, "-I", "-c", _CHILD], input=sql, capture_output=True,
                           text=True, env=env, timeout=120)
    lines = child.stdout.strip().splitlines()
    assert child.returncode == 0, f"the process aborted (rc={child.returncode}): {child.stderr[-300:]}"
    assert lines and lines[0].split()[0] == INERT[sql], lines
    assert lines[-2:] == ["healthy 42", "closed"], lines
