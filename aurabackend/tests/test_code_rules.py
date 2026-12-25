"""Mistakes that came back again and again in docs/BUG_REGISTRY.md, and that ruff has no rule for.

Each check reads the code of the whole backend. When one fails, change the code and not the check; a place that really
has to differ goes into the allow-list with its reason. /determinism (.claude/skills/determinism/SKILL.md) adds more."""
from __future__ import annotations

import ast
import re
from functools import lru_cache
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[1]
_SKIP_DIRS = {"tests", "tests_contract", "__pycache__", ".venv", "node_modules", "alembic", "scripts"}


@lru_cache(maxsize=1)
def _modules() -> dict[str, ast.Module]:
    paths = (p.relative_to(_BACKEND) for p in sorted(_BACKEND.rglob("*.py")))
    return {p.as_posix(): ast.parse((_BACKEND / p).read_text(encoding="utf-8"))
            for p in paths if not _SKIP_DIRS & set(p.parts)}


# ── SQL is quoted in one place ────────────────────────────────────────
# BUG-020, 068, 079, 121, 183, 186, 198 and 199: a name or value put between quotes by hand, which the next quote in
# it closes.

_QUOTERS = {
    "shared/sql_identifiers.py": "the one place that does it",
    "connectors/bigquery_connector.py": "build_table_ref() refuses every name that could close a backtick (BUG-198)",
}
_SQL_WORD = re.compile(r"\b(SELECT|FROM|JOIN|WHERE|INTO|TABLE|VIEW|DESCRIBE|COPY|ATTACH|SET|AS|COALESCE|CAST|LIKE)\b")


def _quotes_by_hand(node: ast.AST) -> bool:
    if isinstance(node, ast.JoinedStr):
        text = "".join(p.value if isinstance(p, ast.Constant) else "\0" for p in node.values)
        return bool(_SQL_WORD.search(text) and re.search(r"""(['"`])\0\1""", text))
    if isinstance(node, ast.Call) and _name(node) == "replace":
        found = [a.value for a in node.args if isinstance(a, ast.Constant)]
        return len(found) == 2 and found[0] in ("'", '"', "`") and found[1] == found[0] * 2
    return False


# ── An async function never waits for a blocking call ─────────────────
# BUG-042, 085, 088, 259, 336, 474, 508 and about twenty more: one uvicorn worker serves everybody, so a query, a file
# or an AI provider's answer that is waited for inside an async function stops every other request. Blocking HTTP,
# subprocess, open() and time.sleep() are ruff's part (ASYNC2.. in pyproject.toml).

_BLOCKING = {
    "execute", "executemany", "executescript", "fetchone", "fetchall", "fetchmany", "fetchdf",
    "read_csv", "read_parquet", "to_csv", "to_parquet",
    # shared.llm_provider: an HTTP request each; the first two ask a local Ollama whether it is there.
    "get_llm", "is_available", "generate", "generate_json",
}


def _name(call: ast.Call) -> str:
    return call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")


def _blocking_calls(module: ast.Module) -> list[ast.Call]:
    found: list[ast.Call] = []

    def visit(node: ast.AST, in_async: bool) -> None:
        if isinstance(node, ast.AsyncFunctionDef):
            in_async = True
        elif isinstance(node, (ast.FunctionDef, ast.Lambda)):
            in_async = False
        elif isinstance(node, ast.Await) and isinstance(node.value, ast.Call):
            for child in ast.iter_child_nodes(node.value):
                visit(child, in_async)
            return
        elif in_async and isinstance(node, ast.Call) and _name(node) in _BLOCKING:
            found.append(node)
        for child in ast.iter_child_nodes(node):
            visit(child, in_async)

    visit(module, False)
    return found


# ── The checks ────────────────────────────────────────────────────────

def test_sql_is_quoted_by_the_shared_quoter():
    by_hand = [f"{name}:{node.lineno}" for name, module in _modules().items() if name not in _QUOTERS
               for node in ast.walk(module) if _quotes_by_hand(node)]
    assert not by_hand, (
        "these places put a value between quotes themselves; use quote_identifier() for a name and quote_literal() "
        f"for a value, both from shared/sql_identifiers.py: {by_hand}")


def test_no_async_function_waits_for_a_blocking_call():
    waiting = [f"{name}:{call.lineno} {_name(call)}()" for name, module in _modules().items()
               for call in _blocking_calls(module)]
    assert not waiting, (
        f"these calls stop every other request until they return; use `await asyncio.to_thread(...)`: {waiting}")


@pytest.mark.parametrize("code, found", [
    ("""f'SELECT * FROM "{table}"'""", True),
    ("""f"COPY t TO '{path}'\"""", True),
    ("""value.replace("'", "''")""", True),
    ("""f'SELECT * FROM {quote_identifier(table)}'""", False),
    ("""f"no column '{name}' in the file\"""", False),
    ("""text.replace("'", "")""", False),
])
def test_the_quoting_check_sees_the_mistake(code, found):
    assert any(_quotes_by_hand(node) for node in ast.walk(ast.parse(code))) is found


@pytest.mark.parametrize("body, found", [
    ("conn.execute('SELECT 1')", 1),
    ("rows = (await asyncio.to_thread(conn.execute, 'SELECT 1')).fetchall()", 1),
    ("if llm.is_available(): pass", 1),
    ("await conn.execute('SELECT 1')", 0),
    ("await asyncio.to_thread(conn.execute, 'SELECT 1')", 0),
    ("await asyncio.to_thread(lambda: conn.execute('SELECT 1').fetchall())", 0),
    ("def read(): return conn.execute('SELECT 1').fetchall()", 0),
])
def test_the_async_check_sees_the_mistake(body, found):
    assert len(_blocking_calls(ast.parse(f"async def f():\n    {body}\n"))) == found
