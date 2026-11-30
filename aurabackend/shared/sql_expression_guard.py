"""Blocklist guard for caller-supplied SQL *expressions* spliced into a
larger, trusted DuckDB query (e.g. a `custom_sql`/`add_column` transform
step's condition or computed-column expression).

This is NOT a general SQL sanitizer -- it can't be, since the expression is
legitimate, arbitrary SQL by design (a WHERE condition, a computed column).
What it blocks is DuckDB's file/network-access surface: the shared DuckDB
connection factory (`shared/duckdb_factory.py`) applies no
`enable_external_access` restriction (it's shared with the legitimate
source-load and sink-write steps on the same connection, so it can't simply
be locked down wholesale), so an unrestricted expression could use
`read_csv_auto`/`ATTACH`/`httpfs`/etc. to read arbitrary local files or
other tenants' data, or reach the network -- regardless of how the
expression's own identifiers/values are quoted.

Originally introduced for `api_gateway/routers/etl.py`'s `custom_sql`
transform step (BUG-053); reused for `pipeline/engine.py`'s ADD_COLUMN and
CUSTOM_SQL steps (BUG-082/083), which had never had this guard applied.

Residual risk, not silently accepted: this is a keyword blocklist, not a
sandboxed connection -- a sufficiently creative DuckDB syntax variant not
covered by the pattern could in principle slip through. Closing this with
certainty would need a genuinely separate, externally-access-disabled
connection for these steps.
"""
from __future__ import annotations

import re
import threading

# BUG-598: DuckDB's logging functions are not covered by enable_external_access=false.
# ``enable_logging(storage='file', ...)`` succeeds on a locked connection, and the next log
# flush -- at close() -- makes DuckDB abort the whole process, so one request took the single
# gateway worker down. Matched on the RAW text, before quoted spans are blanked, so a quoted
# name ("enable_logging"(...)) or a dollar-quoted string cannot hide it; the price is that a
# string literal or column that is literally called one of these three names is refused too.
# This raw-text layer is the second line of defence. The parser-based layer
# (reject_logging_calls, below) is the precise one, and catches what raw text cannot: a name
# built at run time through dynamic SQL, e.g. query('enable_' || 'logging(...)').
# The logging SETTINGS (logging_level, logging_storage, logging_mode) and the duckdb_logs
# table are deliberately not matched (BUG-614): on a locked connection every SET, RESET and
# PRAGMA of a setting is refused by DuckDB's own configuration lock without harming the
# connection, and duckdb_logs is only a read, so refusing them only blocked a tenant that
# analyses its own logs from selecting a column called logging_level.
_LOGGING_ABUSE_PATTERN = re.compile(
    r"enable_logging|disable_logging|truncate_duckdb_logs",
    re.IGNORECASE,
)

_BLOCKED_PATTERN = re.compile(
    r"\b(read_csv(_auto)?|read_parquet|read_json(_auto)?|read_ndjson|"
    r"read_text|read_blob|glob|attach|detach|copy|pragma|install|load|"
    r"httpfs|export|import|database)\b",
    re.IGNORECASE,
)

# BUG-220: an expression is meant to be a single, self-contained SQL *expression*
# (a WHERE condition, a computed column) -- it must never contain a second,
# top-level statement. Without this, the word-level checks above are moot: a
# caller can close out the enclosing parens/CTE and stack ``; EXPORT DATABASE
# '<path>' (FORMAT CSV); --`` (or any other statement) after a semicolon, since
# none of the patterns above look at statement *structure*, only at words that
# appear anywhere in the string. Confirmed live: DuckDB's Connection.execute()
# runs semicolon-separated statements and returns the last one's result, so the
# stacked statement really does run. A semicolon can legitimately appear only
# inside a quoted string literal or identifier, so strip those first.
#
# BUG-311: the quoted spans used to be removed with one regex, which knows nothing
# about comments. A quote inside a block comment -- ``/*'*/ ; DROP TABLE t; -- /*'*/``
# -- opened a "string" that swallowed everything up to the next quote, so the very
# text the checks below inspect was blanked out. The expression is now scanned once,
# left to right, and a comment outside a quoted span is refused: a single expression
# has no use for one.

def _strip_quoted(expr: str) -> str:
    """``expr`` with every quoted string literal / quoted identifier blanked out,
    so a semicolon or keyword inside one is not mistaken for SQL structure.

    Raises ``ValueError`` on a SQL comment or an unterminated quote."""
    out = []
    i, n = 0, len(expr)
    while i < n:
        ch = expr[i]
        if ch in ("'", '"'):
            j = i + 1
            while True:
                j = expr.find(ch, j)
                if j == -1:
                    raise ValueError("expression has an unterminated quote")
                if expr[j:j + 2] == ch * 2:   # doubled quote = escaped quote
                    j += 2
                    continue
                break
            out.append(" ")
            i = j + 1
            continue
        if expr.startswith("/*", i) or expr.startswith("--", i):
            # Everything before the comment is still checked first, so a stacked
            # statement keeps its own, more specific error.
            _reject_structure("".join(out))
            raise ValueError("expression may not contain SQL comments")
        out.append(ch)
        i += 1
    return "".join(out)

# BUG-207: the named list above missed most of DuckDB's file-reading table functions
# (parquet_scan, read_json_objects -- the trailing word boundary defeats the read_json match --
# read_ndjson_objects, sniff_csv, parquet_metadata/schema, read_xlsx, st_read, delta/
# iceberg scans ...). Match them by *family* in call position instead of by exact name,
# and block the functions that run a string as SQL (query / query_table), which would
# otherwise let an obfuscated name ('read_' || 'csv') slip past every pattern here.
# Call position (`name (`) keeps a plain column called e.g. "read_count" legal.
_BLOCKED_CALL_PATTERN = re.compile(
    r"\b(read_\w+|\w+_scan|parquet_\w+|sniff_csv|st_read\w*|iceberg_\w+|delta_\w+|"
    r"duckdb_\w+|query|query_table|json_execute_serialized_sql|getenv|current_setting)\s*\(",
    re.IGNORECASE,
)

# BUG-114: DuckDB also opens a file directly as a table when a bare string
# literal appears where a table reference is expected -- a "replacement
# scan" -- e.g. `SELECT * FROM '/etc/passwd'` or a nested
# `(SELECT col FROM 'other-tenant.csv')`. That never matches a blocked
# keyword above and contains no "://", so it sailed through untouched while
# DuckDB actually opened and read the file. A single-quoted string is
# DuckDB's string-literal syntax; a double-quoted "identifier" after
# FROM/JOIN is a normal (legitimate) quoted table/column reference and is
# deliberately NOT blocked here.
_REPLACEMENT_SCAN_PATTERN = re.compile(r"\b(from|join)\s*\(*\s*'", re.IGNORECASE)


def _reject_structure(bare: str) -> None:
    if ";" in bare:
        raise ValueError(
            "expression may not contain a second statement "
            "(a bare ';' outside a string literal)"
        )


# ── BUG-599: parser-based layer. The keyword scan was bypassable -- a quoted function
# name (``"read_text"(...)``), a dollar-quoted string hiding a stacked ``;``/CALL, and a
# no-paren or stored-view introspection call all slipped past it. DuckDB's own parser (and
# its own lexer, below) resolve the real function and table names, so no spelling trick
# applies, and it accepts only a single read-only query. The keyword scan further down is
# the fallback for when DuckDB cannot be imported; the locked DuckDB connection is the real
# control for file and network access. ──

# Refused by DuckDB's own (already-normalised) function name: file/URL readers, every
# ``*_scan``, the sqlite/postgres/mysql scanners, dynamic SQL
# (query/query_table/json_execute_serialized_sql), DuckDB's logging functions (BUG-598) and
# the introspection functions that leak server paths and the secret lookup (BUG-615).
_BLOCKED_FUNCTION = re.compile(
    r"^(read_\w+|\w+_scan|parquet_\w+|sniff_csv|st_read\w*|iceberg_\w+|delta_\w+|"
    r"duckdb_\w+|pragma_\w+|sqlite_\w+|postgres_\w+|mysql_\w+|glob|which_secret|"
    r"query|query_table|json_execute_serialized_sql|getenv|current_setting|"
    r"enable_logging|disable_logging|truncate_duckdb_logs|enable_profiling|disable_profiling)$",
    re.IGNORECASE,
)

# A table reference that is really a file path (a ``FROM '/x'``/``FROM 'x.csv'``
# replacement scan) or an introspection catalog used without parens (``FROM
# duckdb_databases``, ``FROM pragma_database_list``).
_PATH_LIKE_TABLE = re.compile(
    r"[\\/]|://|^\w:|"
    r"\.(csv|parquet|json|ndjson|duckdb|db|sqlite3?|xlsx?|tsv|txt|parq|gz|zst|arrow|avro)$",
    re.IGNORECASE,
)

_PLACEHOLDER = re.compile(r"\{\{\s*\w+\s*\}\}")

# The calls BUG-598 is about, and the ones that could build such a call at run time.
# enable_logging(storage='file', ...) is the one that bricks a locked connection: every later
# statement on it fails, and releasing it aborts the whole process when the number of failed
# statements is odd. No DuckDB setting prevents it (lock_configuration does not govern the
# function, and no statement can be run on the bricked connection to undo it), so the call
# must never be run: refuse it by name here, before the SQL reaches a connection.
_REFUSED_CALLS = frozenset({
    "enable_logging", "disable_logging", "truncate_duckdb_logs",
    "enable_profiling", "disable_profiling",
    "query", "query_table", "json_execute_serialized_sql",
})

_parse_lock = threading.Lock()
_parse_con = None


class _ParserUnavailable(Exception):
    """DuckDB could not be imported, so the keyword fallback must decide."""


def _parser_connection():
    global _parse_con
    if _parse_con is None:
        import duckdb
        # Parse-only: it never needs files, the network or an extension.
        _parse_con = duckdb.connect(config={
            "enable_external_access": False,
            "autoinstall_known_extensions": False,
            "autoload_known_extensions": False,
        })
    return _parse_con


def _serialized(sql: str):
    """``sql`` parsed by DuckDB as a JSON tree, or None when it is not a single
    valid read-only query (a second statement, a non-query, or malformed)."""
    import json

    from shared.sql_identifiers import quote_literal

    try:
        with _parse_lock:
            row = _parser_connection().execute(
                "SELECT json_serialize_sql(" + quote_literal(sql) + ")"
            ).fetchone()
    except ImportError as exc:
        raise _ParserUnavailable from exc
    except Exception:
        return None
    if not row or not row[0]:
        return None
    try:
        return json.loads(row[0])
    except (ValueError, TypeError):
        return None


_introspection_tables = None


def _introspection_table_names():
    """The names a bare ``FROM name`` can reach as a table function with no parentheses
    (``FROM duckdb_databases``, ``FROM pragma_database_list``): the catalog's own table and
    table-macro functions, and the ``pragma_`` table form of every pragma, that the function
    blocklist names. Matched exactly, so an ordinary table called ``read_events`` or
    ``duckdb_databases_backup`` is not mistaken for one (BUG-616). None when the catalog cannot
    be listed; the caller then falls back to the broad pattern."""
    global _introspection_tables
    if _introspection_tables is None:
        try:
            with _parse_lock:
                rows = _parser_connection().execute(
                    "SELECT DISTINCT lower(function_name) FROM duckdb_functions() "
                    "WHERE function_type IN ('table', 'table_macro') "
                    "UNION SELECT DISTINCT 'pragma_' || lower(function_name) FROM duckdb_functions() "
                    "WHERE function_type = 'pragma'"
                ).fetchall()
        except ImportError as exc:
            raise _ParserUnavailable from exc
        except Exception:
            return None
        _introspection_tables = frozenset(r[0] for r in rows if _BLOCKED_FUNCTION.match(r[0]))
    return _introspection_tables


def _collect(tree, key):
    out = []

    def walk(node):
        if isinstance(node, dict):
            val = node.get(key)
            if isinstance(val, str):
                out.append(val)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(tree)
    return out


def _single_query_tree(expr: str):
    # json_serialize_sql serialises only read-only query statements (SELECT,
    # TABLE, VALUES, DESCRIBE) and reports an error for a second statement, a
    # non-query (COPY/ATTACH/UPDATE/CREATE/CALL/SET/PRAGMA/...) or anything
    # malformed -- so one clean statement already proves "a single read-only
    # query". A bare expression (a WHERE condition, a computed column) is not a
    # statement, so it is retried wrapped in a scalar SELECT; the newline keeps a
    # trailing ``--`` line comment in ``expr`` from eating the wrapper's tail.
    probe = _PLACEHOLDER.sub(" _aura_ph ", expr)
    for candidate in (probe, f"SELECT (\n{probe}\n) AS _aura_guard_col"):
        tree = _serialized(candidate)
        if tree is None or tree.get("error"):
            continue
        if len(tree.get("statements") or []) == 1:
            return tree
    return None


# An identifier as DuckDB's lexer reports it: a double-quoted name or a bare word.
_IDENTIFIER = re.compile(r'"(?:[^"]|"")*"|[^\W\d][\w$]*')


def _lex(sql: str):
    """DuckDB's lexer as ``(index, kind)`` pairs, ``index`` being a position in the Python string.

    ``duckdb.tokenize`` reports offsets into the UTF-8 BYTES of the text. One accented letter,
    CJK character or emoji anywhere before a token shifts every later offset, so a scan that
    indexes the string with them reads the wrong place: ``/* x */ CALL query(...)`` with an
    accented letter in the comment was never seen as a call, and the call aborted the process
    (BUG-619). Raises if the text cannot be encoded or an offset is not a character boundary;
    callers fail closed."""
    import duckdb

    tokens = duckdb.tokenize(sql)
    if sql.isascii():
        return tokens
    index_of = {}
    byte = 0
    for index, char in enumerate(sql):
        index_of[byte] = index
        byte += len(char.encode("utf-8"))
    index_of[byte] = len(sql)
    return [(index_of[offset], kind) for offset, kind in tokens]


def _tokens_call_refused_function(sql: str) -> bool:
    """True if DuckDB's own lexer reads a refused function CALL in ``sql``.

    For text the parser cannot serialise as one read-only query -- CALL, PREPARE, a
    stacked statement, a stored ``CREATE VIEW`` -- where the function names are still plain
    identifiers. Strings (single-quoted, dollar-quoted) and comments are never identifiers,
    and a name that is not followed by ``(`` is a column or table, not a call."""
    try:
        import duckdb
    except ImportError as exc:
        raise _ParserUnavailable from exc
    try:
        tokens = _lex(sql)
    except Exception:
        return True  # not even DuckDB's lexer can read it: fail closed
    named = (duckdb.token_type.identifier, duckdb.token_type.keyword)
    for i, (offset, kind) in enumerate(tokens[:-1]):
        if kind not in named:
            continue
        match = _IDENTIFIER.match(sql, offset)
        if match is None:
            continue
        name = match.group(0)
        if name.startswith('"'):
            name = name[1:-1].replace('""', '"')
        next_offset = tokens[i + 1][0]
        if name.lower() in _REFUSED_CALLS and sql[next_offset:next_offset + 1] == "(":
            return True
    return False


# The keywords that end a PIVOT statement's ON list, at the statement's own nesting level.
_PIVOT_ON_END = frozenset({"using", "group", "order", "limit"})


def _pivot_with_probe_values(sql: str):
    """A PIVOT statement with a dummy ``IN ('x')`` added to every ON column that has none, or
    None when ``sql`` cannot be read that way (BUG-617).

    DuckDB expands a PIVOT with no IN list into several statements (SET, CREATE TYPE, SELECT,
    SET), which ``json_serialize_sql`` refuses to read; with a list it is one SELECT it can read,
    so the same function and table checks apply. The result is only parsed, never run: the text
    only grows by those lists, so every function, table and string the statement names is still
    in it, and anything this cannot place correctly fails to parse and is refused."""
    try:
        import duckdb

        tokens = _lex(sql)
    except Exception:
        return None
    named = (duckdb.token_type.identifier, duckdb.token_type.keyword)
    depth = 0
    in_on_list = False
    has_in = False
    inserts = []
    ended = False
    for offset, kind in tokens:
        char = sql[offset]
        if kind not in named:
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            elif char == "," and depth == 0 and in_on_list:
                if not has_in:
                    inserts.append(offset)
                has_in = False
            continue
        if depth or char == '"':
            continue
        match = _IDENTIFIER.match(sql, offset)
        if match is None:
            return None
        word = match.group(0).lower()
        if not in_on_list:
            in_on_list = word == "on"
        elif word == "in":
            has_in = True
        elif word in _PIVOT_ON_END:
            if not has_in:
                inserts.append(offset)
            ended = True
            break
    if in_on_list and not ended and not has_in:
        inserts.append(len(sql))
    if not inserts:
        return None
    for offset in reversed(inserts):
        sql = sql[:offset] + " IN ('__aura_probe') " + sql[offset:]
    return sql


def _leading_word(sql: str) -> str:
    """The first word of ``sql`` as DuckDB's lexer reads it, lower-cased ('' if there is none)."""
    try:
        tokens = _lex(sql)
    except Exception:
        return ""
    match = _IDENTIFIER.match(sql, tokens[0][0]) if tokens else None
    return match.group(0).lower() if match else ""


def reject_logging_calls(sql: str) -> None:
    """Raise ``ValueError`` if ``sql`` CALLS one of DuckDB's logging functions, or a
    function that runs a string as SQL (BUG-598).

    The precise layer: DuckDB's parser names the functions a query calls, and its lexer does
    the same for statements the parser will not serialise, so quoting, dollar-quoting,
    comments and case cannot hide a call -- and a column, CTE or string that merely contains
    one of the names is left alone. Used on its own for the SQL stored inside a tenant's
    database file, where the raw-text layer would refuse a log-style table that has a column
    named ``enable_logging``."""
    if not sql:
        return
    tree = _single_query_tree(sql)
    if tree is not None:
        refused = any(n.strip().lower() in _REFUSED_CALLS for n in _collect(tree, "function_name"))
    else:
        refused = _tokens_call_refused_function(sql)
    if refused:
        raise ValueError("SQL may not configure DuckDB logging or profiling or run a string as SQL")


def reject_logging_sql(sql: str) -> None:
    """Raise ``ValueError`` if ``sql`` touches DuckDB's logging functions (BUG-598).

    For every place tenant, stored or LLM-authored SQL reaches a locked connection:
    the dashboard and scheduled-query runners, saved-query creation, the
    ``SQLSafetyValidator``, the chat agents and the DuckDB connector, none of which go
    through ``validate_sql_expression``. Two layers: the raw-text pattern (any mention,
    however hidden by quoting; the price is that a string or column that merely mentions
    a name is refused too), then ``reject_logging_calls``, which reads the SQL with DuckDB's
    own parser and lexer and catches what raw text cannot -- a name built at run time
    through dynamic SQL, ``query('enable_' || 'logging(...)')``."""
    if _LOGGING_ABUSE_PATTERN.search(sql or ""):
        raise ValueError("SQL may not configure DuckDB logging")
    try:
        reject_logging_calls(sql)
    except _ParserUnavailable:
        pass  # DuckDB cannot be imported: the raw-text layer above is all there is


def _validate_with_parser(expr: str) -> None:
    # Structural checks first, so a comment, an unterminated quote or a stacked ';'
    # keep their established messages (BUG-311/BUG-220) even though the parser would
    # reject them too. These need no DuckDB.
    bare = _strip_quoted(expr)
    _reject_structure(bare)
    tree = _single_query_tree(expr)
    if tree is None and _leading_word(expr) == "pivot":
        probe = _pivot_with_probe_values(expr)
        tree = _single_query_tree(probe) if probe else None
    if tree is None:
        raise ValueError(
            "expression must be a single read-only query (no second statement, "
            "no COPY/ATTACH/CALL/PRAGMA, no unbalanced parentheses)"
        )
    # The offending name is not echoed: a replacement-scan "table" is the caller's own
    # file path, which must never come back in an error (BUG-189/BUG-284).
    for name in _collect(tree, "function_name"):
        if _BLOCKED_FUNCTION.match(name.strip()):
            raise ValueError(
                "expression may not call file/network, scanner, dynamic-SQL, "
                "logging or introspection functions"
            )
    introspection = _introspection_table_names()
    for table in _collect(tree, "table_name"):
        name = table.strip()
        blocked = name.lower() in introspection if introspection is not None else bool(_BLOCKED_FUNCTION.match(name))
        if _PATH_LIKE_TABLE.search(table) or blocked:
            raise ValueError(
                "expression may not reference a file path or an introspection "
                "catalog as a table (a replacement scan, e.g. FROM '/path')"
            )


def _validate_with_keywords(expr: str) -> None:
    """Keyword/structure fallback used only when ``_validate_with_parser`` raised
    ``_ParserUnavailable`` (DuckDB not importable). A blocklist, so weaker than the
    parser -- the locked DuckDB connection is the real control."""
    bare = _strip_quoted(expr)
    _reject_structure(bare)
    if _BLOCKED_PATTERN.search(bare):
        raise ValueError(
            "expression may not reference file/network access functions "
            "(read_csv, read_parquet, ATTACH, COPY, PRAGMA, INSTALL, LOAD, etc.)"
        )
    if _BLOCKED_CALL_PATTERN.search(bare):
        raise ValueError(
            "expression may not call file-reading, introspection or dynamic-SQL "
            "table functions (read_*, *_scan, parquet_*, sniff_csv, query, ...)"
        )
    if "://" in expr:
        raise ValueError("expression may not reference URIs")
    if _REPLACEMENT_SCAN_PATTERN.search(expr):
        raise ValueError(
            "expression may not reference a file path as a table "
            "(e.g. FROM '/path/to/file') -- DuckDB's replacement-scan syntax"
        )


def validate_sql_expression(expr: str) -> None:
    """Raise ``ValueError`` unless ``expr`` is a single read-only query that calls
    no file/network, scanner, dynamic-SQL, logging or introspection function and
    references no file-path table (BUG-599). DuckDB's own parser decides; the
    keyword scan is only a fallback for when DuckDB cannot be imported. The raw-text
    logging check (BUG-598) runs first, as it always has."""
    if _LOGGING_ABUSE_PATTERN.search(expr):
        raise ValueError("expression may not configure DuckDB logging")
    try:
        _validate_with_parser(expr)
    except _ParserUnavailable:
        _validate_with_keywords(expr)
