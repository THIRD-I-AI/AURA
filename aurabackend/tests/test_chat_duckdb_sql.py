"""Chat writes its SQL for the database that runs it, and corrects a query that database refuses.

BUG-647: the prompt asked for PostgreSQL and the query ran on DuckDB, so "How did revenue change month by
month?" ended in "Scalar Function with name to_char does not exist". These tests run the real chat graph on a
real DuckDB connection; only the model's text is supplied."""
from __future__ import annotations

import os
import sys

import duckdb
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agents.dpc_verifier import extract_single_table
from agents.langgraph_orchestrator import run_orchestrator
from agents.specialists import sql_generator_agent
from agents.specialists.sql_generator_agent import SQLGeneratorAgent
from pipeline import generator

POSTGRES = """SELECT TO_CHAR("day", 'YYYY-MM') AS "month", SUM("revenue") AS "revenue" FROM "orders" GROUP BY 1 ORDER BY 1"""
DUCKDB = """SELECT strftime("day", '%Y-%m') AS "month", SUM("revenue") AS "revenue" FROM "orders" GROUP BY 1 ORDER BY 1"""


@pytest.fixture
def con():
    con = duckdb.connect()
    con.execute("""CREATE TABLE orders AS SELECT * FROM (VALUES
        (DATE '2026-01-05', 10.0, 'unknown'), (DATE '2026-01-20', 5.0, '2'), (DATE '2026-02-03', 7.0, '3')
    ) t("day", "revenue", "qty")""")
    yield con
    con.close()


@pytest.fixture
def ask(con, monkeypatch):
    """Ask the chat graph a question whose model writes ``queries``, one per call."""
    monkeypatch.setenv("AURA_DPC_CHAT_ENABLED", "0")
    asked: list[str] = []

    async def run(*queries: str):
        left = list(queries)

        async def write(self, question, schema):
            asked.append(question)
            return left.pop(0), None

        async def no_explanation(self, sql):
            return None

        monkeypatch.setattr(SQLGeneratorAgent, "_generate_sql", write)
        monkeypatch.setattr(SQLGeneratorAgent, "_explain_sql", no_explanation)
        state = await run_orchestrator("How did revenue change month by month?",
                                       skip_planner=True, skip_analysis=True, duckdb_con=con)
        return state, asked

    return run


def test_the_model_is_asked_for_the_dialect_that_runs():
    assert "DuckDB dialect" in sql_generator_agent._SQL_GEN_PROMPT
    assert "PostgreSQL" not in sql_generator_agent._SQL_GEN_PROMPT
    # Pipeline drafts run on DuckDB too.
    for step in ("add_column", "custom_sql"):
        line = next(ln for ln in generator._SYSTEM_PROMPT.splitlines() if ln.startswith(f'- "{step}"'))
        assert "DuckDB SQL" in line


@pytest.mark.asyncio
async def test_a_refused_query_is_corrected_and_answered(ask):
    state, asked = await ask(POSTGRES, DUCKDB)
    assert state.succeeded, state.errors
    assert state.execution.rows == [["2026-01", 15.0], ["2026-02", 7.0]]
    assert state.sql.sql == DUCKDB, "the answer must show the query it came from"
    assert len(asked) == 2
    assert POSTGRES in asked[1] and "to_char does not exist" in asked[1]


@pytest.mark.asyncio
async def test_a_query_that_runs_is_asked_for_once(ask):
    state, asked = await ask(DUCKDB)
    assert state.succeeded and len(asked) == 1


@pytest.mark.asyncio
async def test_a_second_refusal_ends_it_and_names_the_cause(ask):
    state, asked = await ask(POSTGRES, 'SELECT "reveneu" FROM "orders"', DUCKDB)
    assert len(asked) == 2
    assert "reveneu" in state.errors[-1].message
    assert "reveneu" in state.sql.sql, "the error and the query shown with it must belong together"


@pytest.mark.asyncio
async def test_a_refusal_goes_back_without_the_cell_it_quotes(ask):
    state, asked = await ask('SELECT SUM(CAST("qty" AS INTEGER)) AS "n" FROM "orders"',
                             'SELECT SUM(TRY_CAST("qty" AS INTEGER)) AS "n" FROM "orders"')
    assert state.execution.rows == [[5]]
    assert "Could not convert string (a value)" in asked[1]
    assert "unknown" not in asked[1]


@pytest.mark.asyncio
async def test_only_a_wrong_query_is_tried_again(ask, con):
    """A locked door is not a mistake in the query: another one would only knock again."""
    con.execute("SET enable_external_access = false")
    state, asked = await ask("SELECT * FROM read_csv_auto('C:/secret.csv')", DUCKDB)
    assert not state.succeeded and len(asked) == 1


def test_the_cross_check_reads_duckdb_syntax():
    """An unread query has no table to compute from, so its second calculation is skipped."""
    assert extract_single_table('SELECT SUM("quantity") // 12 AS "boxes" FROM "orders"') == "orders"
