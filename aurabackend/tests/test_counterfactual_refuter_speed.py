"""The checks that try to break an effect finish inside their time limit (BUG-650).

A refuter repeats the baseline estimate 100 times. For a DAG with effect modifiers DoWhy also estimated up to
25 groups of the data each time, which nothing reads: three of the four checks of the lending example ran into
their 30 s limit, and its certificate said that they had not passed."""
from __future__ import annotations

import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

pytest.importorskip("dowhy")

from dowhy.causal_estimator import CausalEstimator

from counterfactual_service.demo_scenarios import get_scenario
from counterfactual_service.engine import run_refuters


def test_a_check_estimates_no_groups_that_nobody_reads(monkeypatch):
    groups: list[int] = []
    estimate = CausalEstimator._estimate_conditional_effects

    def counted(self, *args, **kwargs):
        groups.append(1)
        return estimate(self, *args, **kwargs)

    monkeypatch.setattr(CausalEstimator, "_estimate_conditional_effects", counted)
    # `income` and `dti` act on the outcome alone: effect modifiers.
    scenario = get_scenario("fair_lending")
    query = scenario.query()
    checks = asyncio.run(run_refuters(
        scenario.build_dataset().head(300), query.treatment, query.outcome, query.dag.model_dump(),
        refuters=["placebo"], request_hash="t"))

    assert [(c.refuter, c.error) for c in checks] == [("placebo", None)]
    assert groups == []
