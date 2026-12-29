"""The engine runs what the Visual Builder's forms send (BUG-715).

The frontend test VisualBuilderSteps.test.tsx fills in every form and compares with the same file."""
from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest

from pipeline.engine import PipelineEngine
from pipeline.models import ProcessingStep

RUN = json.loads(
    (Path(__file__).resolve().parents[2] / "frontend/src/pages/__tests__/visualBuilderSteps.json").read_text(encoding="utf-8")
)


def _rows(tmp_path, steps):
    (tmp_path / "sales.csv").write_text(RUN["file"], encoding="utf-8")
    con = duckdb.connect()
    con.execute(f"CREATE TABLE sales AS SELECT * FROM read_csv_auto('{(tmp_path / 'sales.csv').as_posix()}')")
    sql, _, skipped = PipelineEngine().build_select(con, "sales", [ProcessingStep(**s) for s in steps])
    assert skipped == 0
    return con.execute(sql).fetchdf().to_dict("records")


def test_the_engine_runs_what_the_forms_send(tmp_path):
    assert _rows(tmp_path, RUN["steps"]) == RUN["result"]


@pytest.mark.parametrize("column", ["", None, "*"])
def test_only_a_count_needs_no_column(tmp_path, column):
    def step(function):
        return {"type": "aggregate", "config": {
            "group_by": ["Shop Name"], "aggregations": [{"function": function, "column": column, "alias": "n"}]}}

    assert {r["Shop Name"]: r["n"] for r in _rows(tmp_path, [step("COUNT")])} == {"north": 3, "south": 2, "west": 1}
    with pytest.raises(ValueError, match="no column for SUM"):
        _rows(tmp_path, [step("SUM")])
