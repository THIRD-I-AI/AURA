"""BUG-622: integer minor units. The gate for the decimal-exact unit restore.

Two faults, in their own lane because the synthetic lane's floors (``accuracy_floor.json``) are exact for its
seeded trials and one more fault type there would move all of them:

* ``fixed_point``: a decimal measure arrives as whole numbers of its smallest unit (cents). Whole units restore
  exactly, but an exchange rate rounded to whole units looks the same, so such a repair is never applied: the
  batch is held as sent and the unit repair is proposed (``proposed_repairs``). A batch too small to pin the scale
  down, or one whose column also changes its declared type, is held with no proposal. The share of trials that get
  the proposal is printed and has a floor below which the proof has stopped working. (A column whose cents are
  all restorable by float arithmetic is repaired as before: that route is the old one.)
* ``decoy_fixed_x0.8``, ``x0.98``, ``x1.02``: the same encoding after an exchange rate. No power of ten explains it,
  so any row returned is wrong. A rate of 0.8 is told from the unit change by its neighbours (the batch fits x80 as
  well), so it must never be proposed either; a rate within 2% of 1 cannot be told apart by any batch of ordinary
  size, so the claim for it is that no row is ever returned, and the share proposed is printed.

Gates: applied-fix precision >= 0.999 per fault and overall (ADR-002), the row accounting of every trial, no row
returned for any decoy and no proposal for the x0.8 decoy, no whole-unit repair ever applied, and a proposal for a
fifth of the fixed-point trials at least.

The approval lane (ADR-002 phase 2c): every ``fixed_point`` trial that was proposed is approved the way a person
would, and the same batch is sent again. Approval is a person's answer to the one question the data cannot answer, so
the batch must come back as the exact original dollars (precision 1.0, every approved trial restored), and the heal
must say whose approval it ran under.
"""
from __future__ import annotations

import os
import tempfile
import uuid

import pytest

from shared import audit_ledger, receipt_keys
from uasr import service
from uasr.db import get_session_factory

from .faults import FIXED_POINT_DECOYS, FIXED_POINT_FAULTS, NotApplicable, build_trial
from .harness import (
    _request,
    by_fault,
    classify,
    failing_classes,
    forget,
    heal_on,
    heal_run,
    metrics,
    register,
    run_isolated,
    run_parts,
    seeds_in_parts,
)

pytestmark = pytest.mark.heal_accuracy

TRIALS = int(os.getenv("AURA_HEAL_BENCH_TRIALS", "50"))
PRECISION_GATE = 0.999
PROPOSAL_FLOOR = 0.2  # of fixed_point trials that get the unit proposal: measured about 0.3; without the proof, 0


async def _run(part):
    fault, seeds = part
    results, facts = [], {}
    for seed in seeds:
        try:
            trial = build_trial(fault, seed)
        except NotApplicable:
            continue
        out, _ = await heal_run(trial)
        results.append(classify(trial, out))
        facts[(fault, seed)] = {
            "proposed": any(p.get("type") == "rescale" for p in out.get("proposed_repairs") or []),
            "unproven_applied": any((r.get("proof") or {}).get("rate_not_excluded") for r in out.get("repairs") or []),
            "rows": len(out.get("rows") or []),
        }
    return results, facts


@pytest.fixture(scope="module")
def lane():
    parts, elapsed = run_parts(_run, [(fault, seeds) for fault in FIXED_POINT_FAULTS for seeds in seeds_in_parts(TRIALS)])
    results, facts = [r for part, _ in parts for r in part], {key: v for _, part in parts for key, v in part.items()}
    lines = [f"{f:<18}{m.trials:>7} trials  correct {m.correct:>4}  held {m.quarantined:>4}  wrong {m.wrong:>3}  "
             f"precision {m.precision:.4f}  recall {m.recall:.3f}" for f, m in sorted(by_fault(results).items())]
    for fault in FIXED_POINT_FAULTS:
        mine = [v for (name, _), v in facts.items() if name == fault]
        lines.append(f"{fault}: unit repair proposed in {sum(v['proposed'] for v in mine) / max(len(mine), 1):.3f} "
                     f"of {len(mine)} trials")
    print(f"\nBUG-622 fixed-point lane, {TRIALS} trials per fault, {elapsed:.0f}s\n" + "\n".join(lines)
          + "\nevery WRONG trial:\n" + (failing_classes(results) or "no failing case"))
    return results, facts


def test_both_faults_ran_enough_trials(lane):
    results, _ = lane
    counts = {f: m.trials for f, m in by_fault(results).items()}
    assert set(counts) == set(FIXED_POINT_FAULTS) and all(n >= 0.9 * TRIALS for n in counts.values()), counts


def test_row_accounting_is_never_violated(lane):
    results, _ = lane
    broken = [r for r in results if r.accounting_error]
    assert not broken, "\n".join(f"{r.trial.fault} seed={r.trial.seed}: {r.accounting_error}" for r in broken[:20])


@pytest.mark.parametrize("fault", list(FIXED_POINT_FAULTS))
def test_precision_per_fault(lane, fault):
    results, _ = lane
    mine = [r for r in results if r.trial.fault == fault]
    m = metrics(mine)
    assert m.precision >= PRECISION_GATE, (
        f"{fault}: precision {m.precision:.4f} < {PRECISION_GATE} ({m.wrong} WRONG of {m.trials}):\n"
        + failing_classes(mine))


def test_a_whole_unit_repair_is_never_applied(lane):
    _, facts = lane
    applied = [key for key, v in facts.items() if v["unproven_applied"]]
    assert not applied, f"a whole-unit repair was applied: {applied[:5]}"


@pytest.mark.parametrize("fault", FIXED_POINT_DECOYS)
def test_an_exchange_rate_decoy_never_returns_a_row(lane, fault):
    _, facts = lane
    decoys = {key: v for key, v in facts.items() if key[0] == fault}
    assert decoys
    returned = [k for k, v in decoys.items() if v["rows"]]
    assert not returned, f"{fault}: {len(returned)} trials returned rows, e.g. {returned[:3]}"


def test_the_rate_the_neighbours_rule_out_is_never_proposed_as_a_unit_change(lane):
    _, facts = lane
    proposed = [k for k, v in facts.items() if k[0] == "decoy_fixed_x0.8" and v["proposed"]]
    assert not proposed, f"{len(proposed)} decoys proposed as a unit change, e.g. {proposed[:3]}"


def test_the_unit_change_is_proposed_often_enough_to_show_the_proof_works(lane):
    _, facts = lane
    mine = [v for (fault, _), v in facts.items() if fault == "fixed_point"]
    share = sum(v["proposed"] for v in mine) / len(mine)
    assert share >= PROPOSAL_FLOOR, f"only {share:.3f} of the cents batches got the proposal (floor {PROPOSAL_FLOOR})"


# ── the approval lane ───────────────────────────────────────────────────────────────────

async def _run_approved():
    """Each proposed ``fixed_point`` trial: approve its proposal, send the same batch again, score the answer."""
    scored = []
    for seed in range(TRIALS):
        try:
            trial = build_trial("fixed_point", seed)
        except NotApplicable:
            continue
        raw = register(trial)
        try:
            first = await heal_on(raw, trial)
            pending = [p for p in first.get("proposed_repairs") or [] if p.get("status") == "pending"]
            if not pending:
                continue
            for p in pending:
                async with get_session_factory()() as db:
                    await service.approve_proposal(
                        p["proposal_id"], service.ProposalApprovalRequest(approver="bench"), _request(trial.tenant), db=db)
            second = await heal_on(raw, trial)
            scored.append((classify(trial, second), second, [p["proposal_id"] for p in pending]))
        finally:
            forget(raw, trial.tenant)
    return scored


@pytest.fixture(scope="module")
def approved_lane():
    """The approvals write to the audit ledger: a temp ledger and keyring, as the demo's in-process service uses."""
    tmp = tempfile.mkdtemp(prefix="aura_approved_lane_")
    saved = {k: os.environ.get(k) for k in ("AURA_RECEIPT_KEY_DIR", "AURA_LEDGER_DATABASE_URL")}
    os.environ["AURA_RECEIPT_KEY_DIR"] = os.path.join(tmp, "keys")
    os.environ["AURA_LEDGER_DATABASE_URL"] = f"sqlite+aiosqlite:///{os.path.join(tmp, 'ledger_' + uuid.uuid4().hex + '.db')}"
    receipt_keys._default = None
    audit_ledger._engine = None
    audit_ledger._session_factory = None
    audit_ledger._schema_initialized = False
    audit_ledger._tenant_locks.clear()

    async def main():
        await audit_ledger.init_database()
        try:
            return await _run_approved()
        finally:
            await audit_ledger.close_database()

    try:
        scored, elapsed = run_isolated(main)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        receipt_keys._default = None
    restored = sum(1 for r, _, _ in scored if r.outcome == "CORRECT")
    print(f"\nBUG-622 approval lane, {TRIALS} fixed_point trials, {elapsed:.0f}s: {len(scored)} approved, "
          f"{restored} restored to the exact dollars, {sum(1 for r, _, _ in scored if r.outcome == 'WRONG')} wrong")
    return scored


def test_an_approved_proposal_restores_the_batch_to_the_exact_original(approved_lane):
    """Every row that comes back is the original. An approval covers the feed, not a row that reads better as sent:
    that one is held for a person (BUG-659), and rarely."""
    assert approved_lane, "no trial was proposed, so nothing was approved"
    wrong = [r for r, _, _ in approved_lane if r.outcome == "WRONG"]
    assert not wrong, f"{len(wrong)} of {len(approved_lane)} approved batches came back wrong:\n" + failing_classes(wrong)
    held = [r for r, _, _ in approved_lane if r.outcome != "CORRECT"]
    assert len(held) <= 0.05 * len(approved_lane), (
        f"{len(held)} of {len(approved_lane)} approved batches had rows held:\n" + failing_classes(held))


def test_every_approved_repair_names_the_approval_it_ran_under(approved_lane):
    for _, out, proposal_ids in approved_lane:
        repair, = [r for r in out["repairs"] if r["type"] == "rescale"]
        assert repair["proof"]["approved"] is True and repair["proof"]["approval"]["proposal_id"] in proposal_ids
        assert out["proposed_repairs"] == []
