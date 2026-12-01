"""BUG-622: integer minor units. The precision gate for the decimal-exact unit restore.

Two faults, in their own lane because the synthetic lane's floors (``accuracy_floor.json``) are exact for its
seeded trials and one more fault type there would move all of them:

* ``fixed_point``: a decimal measure arrives as whole numbers of its smallest unit (cents). A correct repair
  restores the exact original. A batch that is too small to pin the scale down, or one whose column also changes
  its declared type, is held; that is recall, which is printed, and a floor below which the fix has stopped working.
* ``decoy_fixed_x0.8``: the same encoding after an exchange rate. No power of ten explains it, so any row returned
  is wrong: the batch must be held, however many rows it has.

Gates: applied-fix precision >= 0.999 per fault and overall (ADR-002), and the row accounting of every trial.
"""
from __future__ import annotations

import os

import pytest

from .faults import FIXED_POINT_FAULTS, NotApplicable, build_trial
from .harness import by_fault, classify, failing_classes, heal_run, metrics, run_isolated

pytestmark = pytest.mark.heal_accuracy

TRIALS = int(os.getenv("AURA_HEAL_BENCH_TRIALS", "50"))
PRECISION_GATE = 0.999
RECALL_FLOOR = 0.2  # of fixed_point: measured about 0.33; without the restore it is 0


async def _run():
    results = []
    for fault in FIXED_POINT_FAULTS:
        for seed in range(TRIALS):
            try:
                trial = build_trial(fault, seed)
            except NotApplicable:
                continue
            out, _ = await heal_run(trial)
            results.append(classify(trial, out))
    return results


@pytest.fixture(scope="module")
def lane():
    results, elapsed = run_isolated(_run)
    lines = [f"{f:<18}{m.trials:>7} trials  correct {m.correct:>4}  held {m.quarantined:>4}  wrong {m.wrong:>3}  "
             f"precision {m.precision:.4f}  recall {m.recall:.3f}" for f, m in sorted(by_fault(results).items())]
    print(f"\nBUG-622 fixed-point lane, {TRIALS} trials per fault, {elapsed:.0f}s\n" + "\n".join(lines)
          + "\nevery WRONG trial:\n" + (failing_classes(results) or "no failing case"))
    return results


def test_both_faults_ran_enough_trials(lane):
    counts = {f: m.trials for f, m in by_fault(lane).items()}
    assert set(counts) == set(FIXED_POINT_FAULTS) and all(n >= 0.9 * TRIALS for n in counts.values()), counts


def test_row_accounting_is_never_violated(lane):
    broken = [r for r in lane if r.accounting_error]
    assert not broken, "\n".join(f"{r.trial.fault} seed={r.trial.seed}: {r.accounting_error}" for r in broken[:20])


@pytest.mark.parametrize("fault", list(FIXED_POINT_FAULTS))
def test_precision_per_fault(lane, fault):
    mine = [r for r in lane if r.trial.fault == fault]
    m = metrics(mine)
    assert m.precision >= PRECISION_GATE, (
        f"{fault}: precision {m.precision:.4f} < {PRECISION_GATE} ({m.wrong} WRONG of {m.trials}):\n"
        + failing_classes(mine))


def test_the_restore_works_at_all(lane):
    m = by_fault(lane)["fixed_point"]
    assert m.recall >= RECALL_FLOOR, f"fixed_point recall {m.recall:.3f} < {RECALL_FLOOR}: the exact restore is not firing"
