"""Every step does what it says, on the column it names, wherever it stands in the chain.

BUG-710: "fill all gaps" did nothing after any other step. BUG-713: /etl/execute skipped a step it
could not read and reported success. BUG-715: a pipeline saved from the Visual Builder ran with half
its settings ignored. BUG-716: a cast or filled column was a new one, and later steps read the old.
BUG-717: 7 of the 11 window functions could not run. BUG-719: /etl/execute had no time limit.
"""
from __future__ import annotations

import datetime
import threading

import duckdb
import pytest

import pipeline.engine as engine_module
from pipeline.engine import PipelineEngine
from pipeline.models import (
    STEP_SETTINGS,
    Pipeline,
    PipelineSink,
    PipelineSource,
    PipelineStatus,
    ProcessingStep,
    SinkType,
    SourceType,
    StepType,
)
from shared.storage import get_storage_backend, reset_storage_backend

SALES = b"""id,region,amount,sold,note
1,north,10,2026-01-01,a
2,,,2026-01-02,
3,south,5,,c
4,north,7,2026-01-04,d
"""
DAY = datetime.date


@pytest.fixture(autouse=True)
def _files(tmp_path, monkeypatch):
    monkeypatch.setenv("AURA_UPLOADS_ROOT", str(tmp_path / "uploads"))
    monkeypatch.delenv("AURA_STORAGE_BACKEND", raising=False)
    monkeypatch.setattr(engine_module, "OUTPUT_DIR", str(tmp_path / "out"))
    reset_storage_backend()
    get_storage_backend().write("default", "sales.csv", SALES)
    get_storage_backend().write("default", "managers.csv", b"area,manager\nnorth,Ada\nsouth,Bo\n")
    yield
    reset_storage_backend()


async def _run(*steps: dict):
    return await PipelineEngine().execute(
        Pipeline(
            name="p", source=PipelineSource(type=SourceType.FILE, file_name="sales.csv"),
            steps=[ProcessingStep(**s) for s in steps], sink=PipelineSink(type=SinkType.PREVIEW),
        ),
        preview_only=True, tenant="default",
    )


async def _etl(*steps: dict, **request):
    from starlette.requests import Request

    from api_gateway.routers import etl

    http = Request({"type": "http", "method": "POST", "headers": [], "query_string": b"", "path": "/x"})
    return await etl.etl_execute(
        etl.ETLPipelineRequest(**{"source_file": "sales.csv", "preview_only": True, "transforms": steps, **request}), http)


# What each step makes of the four rows above, by step type: (settings, columns, rows).
STEPS = {
    StepType.FILTER: (
        {"column": "region", "operator": "=", "value": "north"},
        ["id", "note"], [(1, "a"), (4, "d")]),
    StepType.SORT: (
        {"column": "amount", "direction": "DESC"},
        ["id"], [(1,), (4,), (3,), (2,)]),
    StepType.DROP_COLUMNS: (
        {"columns": ["region", "sold", "note"]},
        ["id", "amount"], [(1, 10), (2, None), (3, 5), (4, 7)]),
    StepType.RENAME_COLUMNS: (
        {"mapping": {"amount": "Amount (EUR)"}},
        ["id", "region", "Amount (EUR)", "sold", "note"], None),
    StepType.ADD_COLUMN: (
        {"name": "with tax", "expression": "amount * 2"},
        ["id", "with tax"], [(1, 20), (2, None), (3, 10), (4, 14)]),
    StepType.CAST_TYPE: (
        {"column": "amount", "new_type": "VARCHAR"},
        ["id", "amount"], [(1, "10"), (2, None), (3, "5"), (4, "7")]),
    StepType.FILL_MISSING: (
        {"column": "*", "fill_value": "0"},
        ["id", "region", "amount"], [(1, "north", 10), (2, None, 0), (3, "south", 5), (4, "north", 7)]),
    StepType.DEDUPLICATE: (
        {"columns": ["region"]},
        ["id", "region", "amount", "sold", "note"], 3),
    StepType.AGGREGATE: (
        {"group_by": ["region"], "aggregations": [
            {"function": "SUM", "column": "amount", "alias": "Total amount"}, {"function": "COUNT", "column": "*"}]},
        ["region", "Total amount", "COUNT__"], {("north", 17, 2), ("south", 5, 1), (None, None, 1)}),
    StepType.JOIN: (
        {"join_type": "LEFT", "left_key": "region", "right_key": "area"},
        ["id", "manager"], {(1, "Ada"), (2, None), (3, "Bo"), (4, "Ada")}),
    StepType.WINDOW: (
        {"function": "SUM", "column": "amount", "order_by": "id", "alias": "so far"},
        ["id", "so far"], {(1, 10), (2, 10), (3, 15), (4, 22)}),
    StepType.PIVOT: (
        {"values_column": "amount", "pivot_column": "region", "agg_function": "SUM"},
        ["id", "north", "south"], {(1, 10, None), (2, None, None), (3, None, 5), (4, 7, None)}),
    StepType.UNPIVOT: (
        {"columns": ["region", "note"]},
        ["id", "variable", "value"], {
            (1, "region", "north"), (1, "note", "a"), (3, "region", "south"), (3, "note", "c"),
            (4, "region", "north"), (4, "note", "d")}),
    StepType.LIMIT: ({"count": 2}, ["id"], [(1,), (2,)]),
    StepType.CUSTOM_SQL: (
        {"expression": "SELECT count(*) AS n, max(amount) AS top FROM {{prev}}"},
        ["n", "top"], [(4, 10)]),
}


def _step(kind: StepType) -> dict:
    step = {"type": kind, "config": STEPS[kind][0]}
    if kind == StepType.JOIN:
        step["join_source"] = {"type": "file", "file_name": "managers.csv"}
    return step


def test_every_step_type_has_a_case_here():
    assert set(STEPS) == set(STEP_SETTINGS) == set(StepType) - {StepType.UNION}


@pytest.mark.asyncio
@pytest.mark.parametrize("before", [[], [{"type": "sort", "config": {"column": "id"}}]], ids=["first", "later"])
@pytest.mark.parametrize("kind", list(STEPS), ids=lambda k: k.value)
async def test_a_step_does_the_same_as_the_first_and_as_a_later_step(kind, before):
    _, columns, rows = STEPS[kind]

    run = await _run(*before, _step(kind))
    etl = await _etl(*before, _step(kind))

    assert run.status == PipelineStatus.SUCCESS, run.error
    assert run.steps_skipped == 0
    if rows is None or isinstance(rows, int):
        assert run.columns_out == columns
        assert len(run.preview_data) == (rows or 4)
    else:
        got = [tuple(r[c] for c in columns) for r in run.preview_data]
        assert (set(got) if isinstance(rows, set) else got) == rows
        assert len(got) == len(rows)
    assert etl["status"] == "success", etl
    assert [c["name"] for c in etl["output"]["columns"]] == run.columns_out
    assert etl["output"]["row_count"] == run.rows_written


# ── BUG-710: fill missing ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_fill_all_fills_what_an_earlier_step_left():
    """A pivot is what usually makes the gaps."""
    run = await _run(_step(StepType.PIVOT), {"type": "fill_missing", "config": {"column": "*", "fill_value": "0"}})

    assert run.status == PipelineStatus.SUCCESS, run.error
    assert {(r["id"], r["north"], r["south"]) for r in run.preview_data} == {(1, 10, 0), (2, 0, 0), (3, 0, 5), (4, 7, 0)}


@pytest.mark.asyncio
@pytest.mark.parametrize("earlier", [
    {"type": "rename", "config": {"mappings": {"amount": "paid"}}},
    {"type": "drop_columns", "config": {"columns": ["id"]}},
], ids=["rename", "drop"])
async def test_etl_fill_all_after_the_columns_changed(earlier):
    out = await _etl(earlier, {"type": "fill_missing", "config": {"column": "*", "value": "0"}})

    assert out["status"] == "success", out
    assert [r.get("amount", r.get("paid")) for r in out["preview"]] == [10, 0, 5, 7]


@pytest.mark.asyncio
async def test_whole_numbers_stay_whole():
    out = await _etl({"type": "fill_missing", "config": {"column": "amount", "value": "0"}})

    before = {c["name"]: c["type"] for c in out["source"]["columns"]}
    assert {c["name"]: c["type"] for c in out["output"]["columns"]} == before


@pytest.mark.asyncio
async def test_a_word_fills_the_text_and_leaves_the_dates():
    run = await _run({"type": "fill_missing", "config": {"column": "*", "fill_value": "unknown"}})

    assert run.status == PipelineStatus.SUCCESS, run.error
    assert [(r["region"], r["amount"], r["sold"]) for r in run.preview_data][1:3] == [
        ("unknown", None, DAY(2026, 1, 2)), ("south", 5, None)]


@pytest.mark.asyncio
@pytest.mark.parametrize("run", [_run, _etl], ids=["pipeline", "etl"])
@pytest.mark.parametrize("config,says", [
    ({"column": "sold", "fill_value": "unknown"}, "'unknown' does not fit it"),
    ({"column": "amount", "fill_value": "none"}, "'none' is not a number"),
    ({"column": "region", "strategy": "mean"}, "the mean needs a number column"),
    ({"column": "city", "fill_value": "x"}, "there is no column 'city'"),
    ({"column": "amount", "strategy": "forward"}, "unsupported strategy 'forward'"),
])
async def test_a_fill_that_does_not_fit_the_column_says_so(run, config, says):
    out = await run({"type": "fill_missing", "config": config})

    assert says in (out["error"] if isinstance(out, dict) else out.error)


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy,filled", [("mean", 22 / 3), ("median", 7)])
async def test_one_column_is_filled_with_its_mean_or_median(strategy, filled):
    out = await _etl({"type": "fill_missing", "config": {"column": "amount", "strategy": strategy, "value": "0"}})

    assert out["status"] == "success", out
    assert [r["amount"] for r in out["preview"]] == pytest.approx([10, filled, 5, 7])


# ── BUG-716: later steps see what a step did ──────────────────────────────────

@pytest.mark.asyncio
async def test_a_sum_after_a_fill_and_a_cast_counts_the_new_values():
    get_storage_backend().write("default", "sales.csv", b"shop,price\na,10\na,\na,n/a\nb,4\n")
    run = await _run(
        {"type": "filter", "config": {"condition": "price IS NULL OR price <> 'n/a'"}},
        {"type": "cast_type", "config": {"column": "price", "new_type": "INTEGER"}},
        {"type": "fill_missing", "config": {"column": "price", "fill_value": "2"}},
        {"type": "aggregate", "config": {"group_by": ["shop"], "aggregations": [
            {"function": "SUM", "column": "price", "alias": "Total"}, {"function": "AVG", "column": "price", "alias": "Mean"}]}},
        {"type": "sort", "config": {"column": "Total", "direction": "DESC"}},
    )

    assert run.status == PipelineStatus.SUCCESS, run.error
    assert [tuple(r.values()) for r in run.preview_data] == [("a", 12, 6.0), ("b", 4, 4.0)]


@pytest.mark.asyncio
async def test_a_name_given_to_a_column_is_the_one_later_steps_use():
    run = await _run(
        {"type": "rename_columns", "config": {"mapping": {"amount": "Unit price"}}},
        {"type": "add_column", "config": {"name": "Größe %", "expression": "\"Unit price\" * 100"}},
        {"type": "window", "config": {"function": "RANK", "order_by": "Größe %", "alias": "Rank by size"}},
        {"type": "sort", "config": {"column": "Rank by size"}},
    )

    assert run.status == PipelineStatus.SUCCESS, run.error
    assert run.columns_out == ["id", "region", "Unit price", "sold", "note", "Größe %", "Rank by size"]
    assert [r["id"] for r in run.preview_data] == [3, 4, 1, 2]


@pytest.mark.asyncio
async def test_a_column_added_under_an_existing_name_replaces_it():
    run = await _run(
        {"type": "add_column", "config": {"name": "Amount", "expression": "amount * 100"}},
        {"type": "sort", "config": {"column": "amount"}},
    )

    assert run.status == PipelineStatus.SUCCESS, run.error
    assert len(run.columns_out) == 5
    assert [r["Amount"] for r in run.preview_data] == [500, 700, 1000, None]


# ── BUG-717: window functions ─────────────────────────────────────────────────

@pytest.mark.parametrize("function,column,result", [
    ("ROW_NUMBER", None, [1, 2, 3]), ("RANK", None, [1, 2, 3]), ("DENSE_RANK", None, [1, 2, 3]),
    ("COUNT", None, [1, 2, 3]), ("COUNT", "v", [1, 1, 2]), ("SUM", "v", [4, 4, 5]), ("AVG", "v", [4, 4, 2.5]),
    ("MIN", "v", [4, 4, 1]), ("MAX", "v", [4, 4, 4]), ("LAG", "v", [None, 4, None]), ("LEAD", "v", [None, 1, None]),
])
def test_every_window_function_runs(function, column, result):
    con = duckdb.connect()
    con.execute("CREATE TABLE t AS SELECT * FROM (VALUES (1, 4), (2, NULL), (3, 1)) t(k, v)")
    config = {"function": function, "order_by": "k", **({"column": column} if column else {})}
    sql, _, _ = PipelineEngine().build_select(con, "t", [ProcessingStep(type="window", config=config)])
    assert [r[-1] for r in con.execute(f"{sql} ORDER BY k").fetchall()] == result


# ── BUG-713 / BUG-715: settings under another name, or none ───────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("run", [_run, _etl], ids=["pipeline", "etl"])
@pytest.mark.parametrize("step,says", [
    ({"type": "limit", "config": {"rows": 10}}, "unknown setting 'rows' (it takes: count)"),
    ({"type": "limit", "config": {}}, "count must be a whole number"),
    ({"type": "filter", "config": {}}, "no column or condition"),
    ({"type": "sort", "config": {"by": "id"}}, "unknown setting 'by' (it takes: column, direction)"),
    ({"type": "cast_type", "config": {"column": "amount", "to_type": "MONEY"}}, "unsupported type 'MONEY'"),
    ({"type": "aggregate", "config": {"group_by": ["region"], "aggregations": [{"column": "amount"}]}}, "unsupported aggregate function ''"),
    ({"type": "window", "config": {"function": "SUM", "order_by": "id"}}, "no column for SUM"),
    ({"type": "sort", "config": {"column": "amonut"}}, "amonut"),
])
async def test_a_step_that_cannot_run_fails_the_run_and_says_why(run, step, says):
    out = await run({"type": "sort", "config": {"column": "id"}}, step)

    status, error = (out["status"], out["error"]) if isinstance(out, dict) else (out.status, out.error)
    assert status in ("error", PipelineStatus.FAILED)
    assert says in error


@pytest.mark.asyncio
@pytest.mark.parametrize("run", [_run, _etl], ids=["pipeline", "etl"])
async def test_the_etl_names_of_the_settings_work_in_both(run):
    """Pipelines saved from the Visual Builder hold these, and the /etl endpoints take them."""
    out = await run(
        {"type": "filter", "config": {"condition": "amount > 5 OR region IS NULL"}},
        {"type": "fill_missing", "config": {"column": "amount", "value": "1"}},
        {"type": "rename", "config": {"mappings": {"amount": "paid"}}},
        {"type": "cast_type", "config": {"column": "paid", "to_type": "DOUBLE"}},
        {"type": "aggregate", "config": {"group_by": ["region"], "aggregations": [
            {"func": "sum", "column": "paid", "alias": "total"}, {"func": "COUNT", "column": "*", "alias": "n"}]}},
        {"type": "custom_sql", "config": {"sql": "SELECT region, total * 2 AS total, n FROM {{input}}"}},
        {"type": "sort", "config": {"column": "total", "order": "DESC"}},
    )

    assert (out["status"] if isinstance(out, dict) else out.status) == "success", out
    rows = out["preview"] if isinstance(out, dict) else out.preview_data
    assert [tuple(r.values()) for r in rows] == [("north", 34, 2), (None, 2, 1)]


@pytest.mark.asyncio
async def test_one_column_name_may_stand_for_a_list_of_one():
    run = await _run({"type": "aggregate", "config": {
        "group_by": "region", "aggregations": [{"function": "COUNT", "column": "*", "alias": "n"}]}})

    assert run.status == PipelineStatus.SUCCESS, run.error
    assert {(r["region"], r["n"]) for r in run.preview_data} == {("north", 2), ("south", 1), (None, 1)}


# ── off the event loop, and not for ever ──────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("run", [_run, _etl], ids=["pipeline", "etl"])
async def test_the_steps_are_built_off_the_event_loop(run, monkeypatch):
    """Building one scans the data: "fill all" looks for the columns with gaps."""
    seen = []
    build = PipelineEngine.build_select
    monkeypatch.setattr(PipelineEngine, "build_select",
                        lambda *a, **k: (seen.append(threading.current_thread()), build(*a, **k))[1])

    await run(_step(StepType.FILL_MISSING))

    assert seen and threading.current_thread() not in seen


@pytest.mark.asyncio
@pytest.mark.parametrize("run", [_run, _etl], ids=["pipeline", "etl"])
async def test_steps_that_run_too_long_are_stopped(run, monkeypatch):
    monkeypatch.setattr(engine_module, "TRANSFORM_TIMEOUT_SECONDS", 1.0)

    out = await run({"type": "custom_sql", "config": {
        "expression": "SELECT count(*) AS n FROM range(100000000) a, range(1000) b, {{prev}} WHERE a.range % 7 = b.range % 5"}})

    assert "were stopped" in (out["error"] if isinstance(out, dict) else out.error)
