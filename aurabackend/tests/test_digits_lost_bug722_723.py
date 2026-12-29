"""BUG-722 and BUG-723: a column that arrives as another type is repaired only if its values are the ones it had.

A number does not say how it was written: "01917" sent as 1917 came back as "1917", reported as repaired. A float does
not say which whole number it was: 2004886124585450602 came back as 2004886124585450496. The earlier tests compared
such values as numbers, which cannot see either, so these compare them as they are.

Real DriftDetector, RecoveryLoop and /uasr/heal handler on an isolated SQLite file, as in test_heal_phase2a_repairs.
"""
from __future__ import annotations

import copy
import random

import numpy as np
import pytest

from tests.test_heal_phase2a_repairs import (  # noqa: F401  (fixtures: _isolated_metadata_db, _tables)
    _accounted,
    _heal,
    _isolated_metadata_db,
    _source,
    _tables,
)
from uasr import service
from uasr.actuator_agent import cast_losslessly
from uasr.models import BatchPayload
from uasr.number_text import may_be_single, writing_rules, written


def _single(v) -> float:
    return float(np.float32(v))


def _snowflake(r) -> int:
    return ((478_000_000_000 + r.randrange(10**9)) << 22) | r.randrange(1 << 22)


def _load(value, seed: int, n: int = 300) -> list:
    r = random.Random(seed)
    return [{"n": seed * 100_000 + i, "v": value(r), "paid": round(r.lognormvariate(3, 0.5), 2)} for i in range(n)]


async def _arrives(value, send, n0: int = 300, n: int = 300):
    """What /uasr/heal makes of a load whose column ``v`` arrives as ``send(value)``: (answer, truth, sent)."""
    source, first, truth = _source(), _load(value, 1, n0), _load(value, 2, n)
    service._detector.register_baseline(source, BatchPayload(source_id=source, columns=list(first[0]), rows=first))
    sent = [{**row, "v": send(row["v"])} for row in truth]
    return await _heal(source, copy.deepcopy(sent)), truth, sent


def _same(got: list, truth: list) -> bool:
    return got == truth and [type(r["v"]) for r in got] == [type(r["v"]) for r in truth]


# ── how a text column writes its numbers ──────────────────────────────────────

@pytest.mark.parametrize("texts,rules", [
    (["01917", "94110"], ["05d"]),
    (["94110", "10001"], ["d", "05d"]),
    (["0100", "10000"], ["04d"]),              # a number that outgrew its four digits
    (["0100", "00020"], []),                   # two widths: no one rule writes both
    (["5", "12", "300"], ["d"]),
    (["-5", "12"], ["d"]),
    (["007", "N/A", "", None], ["03d"]),       # what is no number says nothing about how numbers are written
    (["48.00", "19.90"], [".2f"]),
    (["48.0", "19.9"], [".1f", "repr"]),
    (["48", "19.9"], ["shortest"]),
    (["1.9", "1.10"], []),
    (["true", "false"], ["true"]),
    (["True"], ["True"]),
    (["true", "False"], []),
    (["1,234", "5"], []),                      # numbers in a dress that no rule can put on again
    (["$5.00", "7.00"], []),
    (["+5", "6"], []),
    (["1e3", "5"], []),
    (["red", "blue"], []),
    ([None], []),
])
def test_the_baseline_shows_how_its_numbers_are_written(texts, rules):
    assert writing_rules(texts) == rules
    for text in texts:
        if rules and text not in (None, "", "N/A"):
            value = {"true": True, "false": False}[text.lower()] if text.lower() in ("true", "false") else float(text)
            assert {written(value, [rule]) for rule in rules} == {text}


@pytest.mark.parametrize("texts,value,text", [
    (["94110", "10001"], 94111, "94111"),
    (["94110", "10001"], 1917, None),          # '1917' or '01917'
    (["01917", "94110"], -5, None),
    (["48.00", "19.90"], 48, "48.00"),
    (["48.00", "19.90"], 19.955, None),
    (["48.00", "19.90"], 90_071_992_547_409.92, None),  # 2**53 cents: the next one has no float of its own
    (["48", "19.9"], 48.0, "48"),
    (["48", "19.9"], 0.00001, None),           # '1e-05' or '0.00001'
    (["48", "19.9"], 2.0**60, None),
    (["5", "12"], 2**60, str(2**60)),
    (["5", "12"], 2.0**53, None),
    (["true"], 1, None),
    (["red"], 1, None),
])
def test_a_number_is_written_only_if_one_text_is_possible(texts, value, text):
    assert written(value, writing_rules(texts)) == text
    assert cast_losslessly(value, "str", writing_rules(texts)) == (text is not None, text)


@pytest.mark.parametrize("value,cast", [(2.0**53 - 1, (True, 2**53 - 1)), (2.0**53, (False, None)), (2**60, (True, 2**60))])
def test_a_float_with_no_room_for_every_whole_number_is_not_cast_to_one(value, cast):
    assert cast_losslessly(value, "int") == cast


# ── loads whose values are all restored ───────────────────────────────────────

RESTORED = {
    "zip": (lambda r: f"{r.randint(501, 99950):05d}", int),
    "zip as float": (lambda r: f"{r.randint(501, 99950):05d}", float),
    "department": (lambda r: f"{r.randint(1, 40):03d}", int),
    "account": (lambda r: f"{r.randrange(1, 10**8):08d}", int),
    "19 digits": (lambda r: str(_snowflake(r)), int),
    "price": (lambda r: f"{r.lognormvariate(3, 0.6):.2f}", float),
    "salary, whole": (lambda r: f"{r.randrange(30, 400) * 1000}.00", float),
    "quantity": (lambda r: str(r.randint(1, 400)), float),
    "score": (lambda r: repr(r.random()), float),
    "flag": (lambda r: r.choice(["true", "false"]), lambda v: v == "true"),
    "key": (lambda r: r.randrange(2**53), float),
    "revenue in millions": (lambda r: r.randrange(20, 5000) * 10**6, float),
    "count as text": (lambda r: r.randint(1, 40), str),
    "score with a few decimals": (lambda r: r.choice(["1.5", "2.25", "3"]), float),
    "count or N/A": (lambda r: r.choice(["7", "12", "30", "N/A"]), lambda v: float(v) if v != "N/A" else v),
    "price or N/A": (lambda r: r.choice(["7.50", "12.00", "N/A"]), lambda v: float(v) if v != "N/A" else v),
}


@pytest.mark.parametrize("kind", RESTORED)
async def test_repaired_means_every_value_is_the_one_it_was(kind):
    out, truth, _ = await _arrives(*RESTORED[kind])
    assert out["healed"] is True and out["quarantined_rows"] == [], out["errors"]
    assert [(r["type"], r["column"]) for r in out["repairs"]] == [("retype", "v")]
    assert _same(out["rows"], truth)


# ── loads that no longer hold the values ──────────────────────────────────────

LOST = {
    "snowflake as double": (_snowflake, float, "back to int: a float of this size is rounded"),
    "repeated 64-bit key": (lambda r: 2004886124585450602 + 1000 * r.randrange(200), float, "this size is rounded"),
    "amount past 2**53 cents": (lambda r: f"{r.randrange(10**15, 4 * 10**15)}.{r.randrange(100):02d}", float, "is rounded"),
    "order number as 32-bit float": (lambda r: 100_000_000 + r.randrange(10**7), _single, "fits a 32-bit float"),
    "price as 32-bit float": (lambda r: f"{r.randrange(22 * 10**7, 4 * 10**8) / 100:.2f}", _single, "fits a 32-bit float"),
    "score as 32-bit float": (lambda r: repr(r.random()), _single, "fits a 32-bit float"),
    "version": (lambda r: r.choice(["1.9", "1.10", "1.11", "2.0"]), float, "do not show how this column would write it"),
    "name": (lambda r: r.choice(["ann", "bob", "eve"]), len, "do not show how this column would write it"),
    "a few halves": (lambda r: str(r.randint(1, 400)), lambda v: int(v) + (int(v) % 50 == 0) / 2, "carry a fraction"),
    "price, unrounded": (lambda r: f"{r.lognormvariate(3, 0.6):.2f}", lambda v: float(v) * 1.0001, "records 2 decimal place"),
}


@pytest.mark.parametrize("kind", LOST)
async def test_values_that_lost_digits_are_held_and_the_reason_says_so(kind):
    value, send, reason = LOST[kind]
    out, _, sent = await _arrives(value, send)
    assert out["healed"] is False and out["rows"] == [] and out["repairs"] == []
    _accounted(out, sent)
    assert all(reason in q["reason"] for q in out["quarantined_rows"]), out["quarantined_rows"][0]["reason"]


async def test_cents_are_no_surprise_in_a_text_column_that_writes_them():
    """Every salary so far was whole, but "185000.00" shows that the column has room for cents."""
    pays = iter([f"{r * 1000}.00" for r in range(100, 400)] + [f"{r * 1000}.{r % 10 // 9 * 45:02d}" for r in range(100, 400)])
    out, truth, _ = await _arrives(lambda r: next(pays), float)
    assert sum(not row["v"].endswith(".00") for row in truth) == 30
    assert _same(out["rows"], truth), out["quarantined_rows"][0]["reason"]


async def test_only_the_numbers_with_two_possible_texts_are_held():
    """No ZIP code of the baseline starts with a zero, so nothing shows whether 1917 was '01917'."""
    codes = [str(z) for z in random.Random(3).sample(range(10_000, 99_951), 600)]
    texts = iter(codes[:300] + ["01917"] + codes[301:])
    out, truth, _ = await _arrives(lambda r: next(texts), int)
    (held,) = out["quarantined_rows"]
    assert held["index"] == 0 and "it may have been '01917' or '1917'" in held["reason"]
    assert _same(out["rows"], truth[1:])


@pytest.mark.parametrize("floats,places,rounded", [
    ([25_000_000.0], 0, True),                                       # one number of 19 binary digits: may be chance
    ([v * 1e6 for v in (20, 25, 40, 60, 90, 110)], 0, False),        # six of them: is not
    ([_single(100_000_003 + 7 * i) for i in range(300)], 0, True),
    ([_single(100_000_003 + 7 * i) for i in range(300)] + [100_000_001.0], 0, False),  # no 32-bit float holds that one
    ([float(v) for v in range(1, 16_777_216, 99_991)], 0, False),    # up to 2**24 they hold every whole number
    ([1.5, 2.25, 3.0], None, False),
    ([_single(0.1 * i) for i in range(1, 9)], None, True),
    ([0.0], None, False),
    ([], 0, False),
    ([1e300, 5.0], 0, False),
])
def test_a_32_bit_float_shows_by_the_digits_it_leaves(floats, places, rounded):
    assert may_be_single(floats, places) is rounded


async def test_a_baseline_without_the_rules_is_never_guessed_at():
    source, first = _source(), _load(RESTORED["zip"][0], 1)
    service._detector.register_baseline(source, BatchPayload(source_id=source, columns=list(first[0]), rows=first))
    state = service._detector._store.load(source)
    state.baseline["v"].written_as = None
    service._detector._store.save(source, state)
    out = await _heal(source, [{**row, "v": int(row["v"])} for row in _load(RESTORED["zip"][0], 2)])
    assert out["rows"] == [] and "does not hold how this column writes its numbers" in out["quarantined_rows"][0]["reason"]


def test_a_new_profile_without_rows_keeps_the_rules():
    """mapek_worker registers distributions alone, which do not show how a text was written."""
    source, first = _source(), _load(RESTORED["zip"][0], 1)
    batch = BatchPayload(source_id=source, columns=list(first[0]), rows=first)
    service._detector.register_baseline(source, batch)
    service._detector.register_baseline(source, service._detector._compute_distributions(batch))
    assert service._detector.baseline_distributions(source)["v"].written_as == ["05d"]
