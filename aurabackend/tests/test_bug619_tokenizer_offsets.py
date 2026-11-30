"""BUG-619: the BUG-598 guard could be bypassed with one non-ASCII character.

For SQL that is not a single SELECT (CALL, PREPARE, a stacked statement, a stored CREATE VIEW) the
guard reads DuckDB's own lexer. ``duckdb.tokenize`` reports offsets into the UTF-8 BYTES of the
text, and the guard indexed the Python string with them, so any accented letter, CJK character or
emoji earlier in the text -- in a comment, in an unrelated string literal, in an earlier statement
-- shifted every later token and the call that aborts the whole single-worker process was never
seen. Found by the independent adversarial review of the merged guard. These tests use real DuckDB
and real non-ASCII text."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys

import duckdb
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from safety import SQLSafetyValidator  # noqa: E402
from shared import sql_expression_guard as guard  # noqa: E402
from shared.sql_expression_guard import reject_logging_calls, reject_logging_sql  # noqa: E402

DYNAMIC = "query('SELECT * FROM enable_' || 'logging(storage=''file'', storage_path=''/tmp/x'')')"

# Text that puts a multi-byte character before the call, in every place one can sit.
PREFIXES = {
    "accented letter in a comment": "/* café */ ",
    "accented letter in an earlier string": "SELECT 'café'; ",
    "CJK in a comment": "/* 中文 */ ",
    "emoji in a string": "SELECT '\U0001F600'; ",
    "combining accent": "/* é */ ",
    "right-to-left mark": "/* ‏ */ ",
    "accented column alias": 'SELECT 1 AS "région"; ',
    "two-byte letter in a quoted identifier": 'SELECT 1 AS "ü"; ',
}


@pytest.mark.parametrize("prefix", list(PREFIXES.values()), ids=list(PREFIXES))
def test_a_non_ascii_character_before_the_call_does_not_hide_it(prefix):
    sql = prefix + "CALL " + DYNAMIC
    with pytest.raises(ValueError):
        reject_logging_sql(sql)
    with pytest.raises(ValueError):
        reject_logging_calls(sql)
    assert not SQLSafetyValidator().validate(sql).is_valid


@pytest.mark.parametrize("sql", [
    "CALL query ('SELECT 1')",  # a no-break space where DuckDB reads a separator
    "PREPARE p AS SELECT * FROM query('SELECT 1')",
    "/* café */ PREPARE p AS SELECT * FROM query_table('t')",
    "/* café */ CREATE VIEW v AS SELECT * FROM query('SELECT 1')",
    "SELECT 'é'; SELECT * FROM json_execute_serialized_sql('{}')",
    "/* é */ CALL enable_logging(storage='file')",
    '/* é */ CALL "query"(\'SELECT 1\')',
    "/* é */ CALL QUERY ('SELECT 1')",
])
def test_other_call_forms_are_refused_with_non_ascii_text_around_them(sql):
    with pytest.raises(ValueError):
        reject_logging_sql(sql)


@pytest.mark.parametrize("sql", [
    "SELECT region AS \"région\", count(*) FROM ventes WHERE ville = 'Zürich' GROUP BY 1",
    "SELECT '日本語' AS s",
    "WITH été AS (SELECT 1 AS a) SELECT a FROM été",
    "/* café */ CREATE VIEW v AS SELECT 'café' AS a",
    "SELECT 'café'; SELECT query FROM t",
    "SELECT '\U0001F600' AS e, 1 AS query",
])
def test_non_ascii_analyst_sql_that_calls_nothing_dangerous_still_passes(sql):
    reject_logging_sql(sql)


def test_the_lexer_wrapper_maps_byte_offsets_to_character_positions():
    sql = "/* café 中\U0001F600 */ CALL query('x')"
    words = []
    for index, kind in guard._lex(sql):
        match = guard._IDENTIFIER.match(sql, index)
        if kind in (duckdb.token_type.identifier, duckdb.token_type.keyword) and match:
            words.append((index, match.group(0).lower()))
    assert [w for _, w in words] == ["call", "query"]
    assert all(sql[i:].lower().startswith(w) for i, w in words)
    # plain ASCII is untouched
    ascii_sql = "CALL query('x')"
    assert guard._lex(ascii_sql) == duckdb.tokenize(ascii_sql)


def test_text_that_cannot_be_encoded_is_refused_not_crashed_on():
    """A lone surrogate cannot be sent to DuckDB; the guard must refuse it, not raise
    UnicodeEncodeError (which no caller expects)."""
    with pytest.raises(ValueError):
        reject_logging_calls("CALL query('\ud800')")


# ── stored objects and the connector ─────────────────────────────────────────────────────

def _store(statements, path=None):
    con = duckdb.connect(path) if path else duckdb.connect()
    try:
        for statement in statements:
            con.execute(statement)
        if not path:
            from shared.duckdb_factory import reject_stored_logging_calls

            reject_stored_logging_calls(con)
    finally:
        con.close()  # unlocked, so the log file it opened is writable


def test_a_stored_view_with_non_ascii_text_cannot_hide_a_logging_call(tmp_path):
    log = tmp_path.as_posix() + "/logs"
    with pytest.raises(ValueError):
        _store([f"CREATE VIEW boom AS SELECT 'café' AS a FROM enable_logging(storage='file', storage_path='{log}')"])


def test_the_connector_refuses_a_file_whose_view_hides_a_call_behind_non_ascii_text(tmp_path):
    from connectors.base import ConnectorConfig
    from connectors.base import SourceType as CSourceType
    from connectors.duckdb_connector import DuckDBConnector

    poisoned = tmp_path / "p.duckdb"
    _store([f"CREATE VIEW boom AS SELECT '中文' AS a FROM enable_logging(storage='file', "
            f"storage_path='{tmp_path.as_posix()}/l')"], path=str(poisoned))
    conn = DuckDBConnector(ConnectorConfig(source_type=CSourceType.DUCKDB, name="x", connection_string=str(poisoned)))

    async def go():
        assert await conn.connect() is False
        assert conn._conn is None

    asyncio.run(go())


# ── why this matters: the payload really aborts a locked connection ─────────────────────

_CHILD = r'''
import sys, duckdb
con = duckdb.connect(config={"enable_external_access": False, "autoinstall_known_extensions": False,
                             "autoload_known_extensions": False})
con.execute("SET enable_external_access=false"); con.execute("SET lock_configuration=true")
for statement in sys.stdin.read().split("@@"):
    try:
        con.execute(statement).fetchall()
    except Exception:
        pass
try:
    con.execute("SELECT * FROM no_such_table_zzz")
except Exception:
    pass
con.close()
print("closed ok")
'''


def test_the_payload_is_real_it_aborts_a_locked_connection_when_nothing_refuses_it(tmp_path):
    """A control, so the refusals above are not vacuous. If DuckDB stops aborting here the bug is
    fixed upstream and this is skipped, not failed."""
    sql = f"CALL query('SELECT * FROM enable_' || 'logging(storage=''file'', storage_path=''{tmp_path.as_posix()}/l'')')"
    child = subprocess.run([sys.executable, "-I", "-c", _CHILD], input=sql, capture_output=True,
                           text=True, encoding="utf-8", timeout=120)
    if child.returncode == 0:
        pytest.skip("DuckDB no longer aborts on a logging call over a locked connection")
    assert child.returncode != 0 and "closed ok" not in child.stdout
