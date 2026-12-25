"""The examples on the public front page are what the product does (BUG-646).

The page used to show a mock-up certificate with a shortened hash nobody could check. Its examples are now
recorded runs; these tests replay each one on the real code, so the page cannot drift from the product."""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from pathlib import Path

import duckdb
import pandas as pd
import pytest

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, str(_REPO / "uasr_sdk" / "src"))
sys.path.insert(0, str(_REPO / "uasr_sdk" / "examples"))

import vendor_feed_demo as demo  # noqa: E402

_LANDING = _REPO / "frontend" / "src" / "landing"
EXAMPLES = json.loads((_LANDING / "examples.json").read_text(encoding="utf-8"))
ORDERS = _REPO / "frontend" / "public" / "landing" / "orders.csv"


def test_the_question_gives_the_shown_rows_on_the_file_visitors_can_download():
    con = duckdb.connect()
    con.execute(f"CREATE TABLE orders AS SELECT * FROM read_csv_auto('{ORDERS.as_posix()}')")
    shown = [(r["product"], r["average"]) for r in EXAMPLES["question"]["rows"]]
    assert [(p, round(v, 2)) for p, v in con.execute(EXAMPLES["question"]["sql"]).fetchall()] == shown
    # "A second calculation gave the same numbers."
    second = pd.read_csv(ORDERS).groupby("product")["revenue"].mean().round(2)
    assert second.to_dict() == dict(shown)


@pytest.fixture(scope="module")
def week():
    """The demo's days, each as large as the page shows it: the demo's own Thursday has grown since that run."""
    sizes = [b["sent"] for b in EXAMPLES["batches"]]
    drops = [(day, story, {**spec, "n": n}) for (day, story, spec), n in zip(demo.DROPS, sizes)]
    service = demo.InProcessService()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(demo, "DROPS", drops)
        try:
            return demo.run_demo("http://uasr.local", transport=service, quiet=True)
        finally:
            service.shutdown()


@pytest.mark.parametrize("index, day", list(enumerate(["Mon", "Tue", "Wed", "Thu"])))
def test_each_batch_ends_as_the_page_says(week, index, day):
    shown, got = EXAMPLES["batches"][index], week[day]["auto_heal_proven"]
    assert (shown["loaded"], shown["held"]) == (got["clean"], got["held"])
    assert shown["loaded"] + shown["held"] == shown["sent"]
    assert shown["repairs"] == got["applied"]
    assert bool(shown["alerts"]) == bool(got["alerts"])


def _points(text: str) -> float:
    return float(text.replace("\u2212", "-"))


def test_the_compas_figures_are_what_the_engine_finds():
    """Without the AI critic: the figures and the verdict do not depend on it."""
    pytest.importorskip("econml")
    from counterfactual_service import engine
    from counterfactual_service.demo_scenarios import get_scenario
    from counterfactual_service.verdict import significance_verdict

    page = (_LANDING / "compasResult.ts").read_text(encoding="utf-8")
    scenario = get_scenario("compas_recidivism")
    df, query = scenario.build_dataset(), scenario.query()
    request = engine._request_hash(query, engine._dataset_fingerprint(df), None)
    dag = query.dag.model_dump()
    estimates = asyncio.run(engine.run_estimators(
        df.copy(), query.treatment, query.outcome, dag, methods=["double_ml", "tmle"], request_hash=request))
    checks = asyncio.run(engine.run_refuters(df.copy(), query.treatment, query.outcome, dag, request_hash=request))

    assert re.search(r"records: '([^']+)'", page).group(1) == f"{len(df):,}"
    rates = df.groupby("african_american")["two_year_recid"].mean()
    assert _points(re.search(r"rawGap: '([^']+)'", page).group(1)) == pytest.approx(100 * (rates[1] - rates[0]), abs=0.1)

    shown = re.findall(r"method: '([^']+)', point: '([^']+)', ci: '(\S+) to (\S+)'", page)
    found = {e.method: e for e in estimates}
    assert [name for name, *_ in shown] == ["Double machine learning", "Targeted max. likelihood"]
    for (_, *figures), method in zip(shown, ["double_ml", "tmle"]):
        e = found[method]
        # A tenth of a point: another platform's rounding, not another result.
        assert [_points(f) for f in figures] == pytest.approx([100 * e.point, 100 * e.ci_lower, 100 * e.ci_upper], abs=0.1)

    passed = {c.refuter: c.passed for c in checks}
    said = dict(re.findall(r"name: '([^']+)', result: '([^']+)'", page))
    assert {name: result == "passed" for name, result in said.items()} == {
        "Placebo treatment": passed["placebo"], "Random common cause": passed["random_common_cause"],
        "Data subset": passed["data_subset"], "E-value sensitivity": passed["sensitivity"],
    }
    assert re.search(r"verdict: '([^']+)'", page).group(1) == significance_verdict(estimates)["label"]
