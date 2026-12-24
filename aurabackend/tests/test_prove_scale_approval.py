"""``prove_scale`` with a person's approval (ADR-002 phase 2c): what it waives and what it does not.

A batch in whole units (integer cents) is held to a mean test that guesses whether the factor is a unit change or an
exchange rate near it. A person has answered that, so the test is waived for the factor they approved; the ordinary
proof (range, moments, histogram, neighbours, exact restore) is not."""
from __future__ import annotations

import logging
import random

import pytest

from uasr.actuator_agent import prove_scale
from uasr.drift_detector import DriftDetector
from uasr.models import BatchPayload

logging.disable(logging.CRITICAL)


def _dist(seed: int = 5):
    rnd = random.Random(seed)
    rows = [{"id": i, "amount": round(rnd.gauss(100, 8), 2)} for i in range(1000)]
    det = DriftDetector()
    det.register_baseline("probe", BatchPayload(source_id="probe", batch_id="b0", columns=["id", "amount"], rows=rows))
    return det.baseline_distributions("probe")["amount"]


def _cents(shift: float, n: int = 2000, seed: int = 77) -> list:
    """``n`` amounts with their mean moved by ``shift`` (about 8/sqrt(n) per standard error), as integer cents."""
    rnd = random.Random(seed)
    return [int(round(round(rnd.gauss(100 + shift, 8), 2) * 100)) for _ in range(n)]


def test_a_mean_a_few_standard_errors_off_is_refused_unless_the_factor_is_approved():
    dist, values = _dist(), _cents(1.2)  # about 3.9 standard errors from the baseline's mean
    power, proof = prove_scale(values, dist)
    assert power is None and "fits only loosely" in proof["reason"]

    power, proof = prove_scale(values, dist, {"100.0"})
    assert power == 2 and proof["factor"] == 100.0
    assert proof["rate_not_excluded"] is True and proof["approved"] is True


def test_a_lapsed_approval_lets_the_batch_be_proposed_and_never_marks_it_approved():
    dist, values = _dist(), _cents(1.2)
    power, proof = prove_scale(values, dist, (), {"100.0"})
    assert power == 2 and proof["mean_z"] > 3.0 and "approved" not in proof
    power, proof = prove_scale(values, dist, (), {"10.0"})
    assert power is None and "fits only loosely" in proof["reason"]


def test_an_approval_of_another_factor_waives_nothing():
    dist, values = _dist(), _cents(1.2)
    for other in ({"10.0"}, {"1000.0"}, {"0.01"}):
        power, proof = prove_scale(values, dist, other)
        assert power is None and "fits only loosely" in proof["reason"]


def test_an_approval_does_not_widen_the_ordinary_proof():
    dist, values = _dist(), _cents(1.8)  # past five standard errors: the moments test of every proof refuses it
    for approved in ((), {"100.0"}):
        power, proof = prove_scale(values, dist, approved)
        assert power is None and "no power of ten" in proof["reason"]


def test_an_approval_does_not_waive_the_neighbour_test():
    # x0.8 of cents (a euro feed at 0.8) fits x80 as well as x100: approved or not, the scale is not pinned down.
    dist = _dist()
    rnd = random.Random(31)
    values = [int(round(round(rnd.gauss(100, 8), 2) * 0.8 * 100)) for _ in range(2000)]
    for approved in ((), {"100.0"}, {"80.0"}):
        power, proof = prove_scale(values, dist, approved)
        assert power is None, proof


def test_a_clean_batch_in_whole_units_is_proven_with_or_without_an_approval_and_is_marked_only_when_approved():
    dist, values = _dist(), _cents(0.0)
    power, proof = prove_scale(values, dist)
    assert power == 2 and proof["rate_not_excluded"] is True and "approved" not in proof
    power, proof = prove_scale(values, dist, {"100.0"})
    assert power == 2 and proof["approved"] is True


def test_a_baseline_stored_before_roundness_was_measured_leaves_the_question_to_a_person():
    # Cents sent x1000 end in a zero that a rate would not leave, unless the column's own numbers are round. A baseline
    # an older version stored does not say whether they are.
    dist = _dist()
    values = [int(round(v * 10)) for v in _cents(0.0)]
    power, proof = prove_scale(values, dist)
    assert power == 3 and "rate_not_excluded" not in proof
    power, proof = prove_scale(values, dist.model_copy(update={"round_shares": None}))
    assert power == 3 and proof["rate_not_excluded"] is True


def test_a_batch_that_is_not_in_whole_units_is_never_marked_approved():
    # Float products carry their own evidence (19.99 * 100 = 1998.9999999999998), so there is nothing to waive.
    dist = _dist()
    rnd = random.Random(9)
    values = [round(rnd.gauss(100, 8), 2) * 1000.0 + 0.000001 for _ in range(300)]  # past the column's decimals, noisy
    power, proof = prove_scale(values, dist, {"1000.0"})
    assert "approved" not in proof and "rate_not_excluded" not in proof


@pytest.mark.parametrize("approved", [(), [], set(), frozenset(), {"100.0"}])
def test_prove_scale_takes_any_collection_of_approved_factors(approved):
    power, _ = prove_scale(_cents(0.0), _dist(), approved)
    assert power == 2
