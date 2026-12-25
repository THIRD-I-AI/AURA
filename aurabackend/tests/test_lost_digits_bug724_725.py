"""BUG-724 and BUG-725: a load whose numbers lost digits at the source, while their type stayed, is not clean.

12.99 arrived as 13, a 19-digit id as the float next to it, the ZIP code '01917' as '1917', and every check passed: the
range, the mean and the histogram hardly move. What such a load no longer has is the digits themselves.

Real DriftDetector, RecoveryLoop and /uasr/heal handler, as in test_digits_lost_bug722_723.
"""
from __future__ import annotations

import pytest

from tests.test_digits_lost_bug722_723 import (  # noqa: F401  (fixtures: _isolated_metadata_db, _tables)
    _arrives,
    _isolated_metadata_db,
    _load,
    _single,
    _snowflake,
    _tables,
)
from uasr.drift_detector import DriftDetector
from uasr.lost_digits import digits_used, lost_digits, lost_zeros
from uasr.models import BatchPayload, DriftType
from uasr.reflector_agent import _what_changed


def _price(r) -> float:
    return round(r.lognormvariate(3, 0.5), 2)


def _spreadsheet(n: int) -> int:
    """A spreadsheet keeps fifteen digits."""
    return n // 10 ** (len(str(n)) - 15) * 10 ** (len(str(n)) - 15)


# kind of loss: (a value of the column, how it arrives, what the reason says)
LOST = {
    "price rounded": (_price, lambda v: float(round(v)), "300 of 300 values are whole numbers"),
    "price cut off": (_price, lambda v: float(int(v)), "300 of 300 values are whole numbers"),
    "price with one place left": (_price, lambda v: round(v, 1), "at most 1 decimal place,"),
    "price as text": (lambda r: f"{_price(r):.2f}", lambda v: str(round(float(v))), "are whole numbers"),
    "price in 32-bit floats": (lambda r: _single(_price(r)), lambda v: float(round(v)), "are whole numbers"),
    "cents of whole dollars": (lambda r: round(_price(r) * 100), lambda v: round(v, -2), "multiples of 100,"),
    "salary to the hundred": (lambda r: round(r.lognormvariate(8, 0.4), 2), lambda v: float(round(v, -2)), "multiples of 100,"),
    "rate with two places left": (lambda r: round(r.uniform(0.05, 0.3), 4), lambda v: round(v, 2), "at most 2 decimal places,"),
    "coordinate": (lambda r: round(r.uniform(40, 41), 6), lambda v: round(v, 2), "at most 2 decimal places,"),
    "measurement": (lambda r: r.gauss(21, 3), lambda v: float(round(v)), "are whole numbers"),
    "id through a float": (_snowflake, lambda v: int(float(v)), "a float holds exactly"),
    "id through a spreadsheet": (_snowflake, _spreadsheet, "multiples of 10,000,"),
    "card number as text": (lambda r: str(r.randrange(4 * 10**15, 5 * 10**15)), lambda v: str(_spreadsheet(int(v))), "multiples of 10,"),
    "ZIP code as text": (lambda r: f"{r.randrange(501, 99950):05d}", lambda v: str(int(v)), "different codes have fewer than 5 digits"),
}


@pytest.mark.parametrize("kind", LOST)
async def test_a_load_that_lost_digits_is_held_and_the_reason_says_so(kind):
    value, send, says = LOST[kind]
    out, truth, sent = await _arrives(value, send)
    assert sent != truth
    assert (out["healed"], out["rows"], len(out["quarantined_rows"])) == (False, [], 300), out["reason"]
    assert out["reason"].startswith("Digits are missing that no repair can bring back: v: ") and says in out["reason"]


# what looks alike and is none: (a value of the column, how it arrives)
KEPT = {
    "prices": (_price, lambda v: v),
    "text without the last zero": (lambda r: f"{_price(r):.2f}", lambda v: repr(float(v))),
    "32 bits to 64": (lambda r: _single(_price(r)), lambda v: round(v, 2)),
    "64 bits to 32": (_price, _single),
    "coordinate, the sixth place": (lambda r: round(r.uniform(40, 41), 6), lambda v: round(v, 5)),
    "measurement, one place left": (lambda r: r.gauss(21, 3), lambda v: round(v, 1)),
    "every second amount is whole": (lambda r: _price(r) if r.random() < 0.5 else float(round(_price(r))), lambda v: v),
    "ids": (_snowflake, lambda v: v),
    "ZIP codes": (lambda r: f"{r.randrange(501, 99950):05d}", lambda v: v),
}


@pytest.mark.parametrize("kind", KEPT)
async def test_a_load_that_kept_its_digits_passes(kind):
    out, _, sent = await _arrives(*KEPT[kind])
    assert (out["healed"], out["rows"], out["quarantined_rows"]) == (True, sent, []), out["reason"]


def _batch(source: str, rows: list) -> BatchPayload:
    return BatchPayload(source_id=source, columns=list(rows[0]), rows=rows)


def test_the_finding_names_the_column_and_teaches_the_detector_nothing():
    det = DriftDetector()
    det.register_baseline("s", _batch("s", _load(_price, 1)))
    found = det.detect(_batch("s", [{**row, "v": float(round(row["v"]))} for row in _load(_price, 2)]))
    assert (found.drift_types, found.drift_vector["type"], found.affected_columns) == ([DriftType.SCHEMA], "lost_digits", ["v"])
    assert _what_changed(found).startswith("The values of column 'v' have fewer digits than in the baseline.")
    assert det._store.load("s").kl_history == []
    assert not det.detect(_batch("s", _load(_price, 3))).drift_detected
    assert len(det._store.load("s").kl_history) == 1


def test_dollars_that_arrive_as_whole_cents_stay_a_change_of_unit():
    """They have no decimal places either, but the repair brings them back."""
    det = DriftDetector()
    det.register_baseline("s", _batch("s", _load(_price, 1)))
    found = det.detect(_batch("s", [{**row, "v": round(row["v"] * 100)} for row in _load(_price, 2)]))
    assert (found.drift_types, found.affected_columns) == ([DriftType.STATISTICAL], ["v"])


def test_a_baseline_from_before_the_counts_is_not_compared():
    det = DriftDetector()
    det.register_baseline("s", _batch("s", _load(_price, 1)))
    st = det._store.load("s")
    assert st.baseline["v"].digits["all"][1] == 300
    st.baseline["v"].digits = None
    det._store.save("s", st)
    assert not det.detect(_batch("s", [{**row, "v": float(round(row["v"]))} for row in _load(_price, 2)])).drift_detected


def test_a_new_profile_without_rows_keeps_the_counts():
    det = DriftDetector()
    batch = _batch("s", _load(_price, 1))
    det.register_baseline("s", batch)
    counts = det.baseline_distributions("s")["v"].digits
    det.register_baseline("s", det._compute_distributions(batch))
    assert counts and det.baseline_distributions("s")["v"].digits == counts


# ── which digits a column uses ────────────────────────────────────────────────

@pytest.mark.parametrize("values,uses", [
    ([12.5, 13.0, 13, 0, None, "", "N/A", True, float("nan"), float("inf")], {"all": [2, 3], "0": [1, 1], "1": [2, 3]}),
    ([1200, 1250, 1255, 1255], {"all": [3, 4], "3": [3, 4], "2": [2, 3], "1": [1, 2]}),
    ([0.1 + 0.2, 1.1 * 1.1], {"0": [2, 2], "-1": [1, 1]}),                       # 0.30000000000000004 has one place
    ([_single(12.99), _single(7.5)], {"0": [2, 2], "-1": [1, 1]}),               # 12.989999771118164 has two
    (["01917", " 12.50 ", "1e3"], {"all": [3, 3], "0": [1, 1], "2": [2, 2]}),
    ([2**53, 2**53 + 1, 2**60, 10**30 + 1], {"all": [4, 4], "float": [2, 2]}),
    ([-7, -10], {"all": [2, 2], "1": [1, 1]}),
    (["blue"], {}),
])
def test_what_is_counted(values, uses):
    counted = digits_used(values)
    assert {key: counted.get(key) for key in uses} == uses
    assert uses or not counted


def _lost(was: list, now: list, spread: float = 15.0):
    return lost_digits(digits_used(was), digits_used(now), spread)


def test_a_few_values_are_no_evidence():
    prices = [n + 0.99 for n in range(1, 301)]
    assert _lost(prices, [13.0] * 300) is None                                   # one price in every row
    assert _lost(prices, [13.0, 25.0]) is None
    assert _lost(prices, [float(n) for n in range(10, 17)]) == "7 of 7 values are whole numbers, in the baseline 0 of 300"
    assert _lost(prices[:2], [float(n) for n in range(300)]) is None             # two rows are no baseline
    mostly_whole = [float(n) for n in range(1, 201)] + prices[:100]
    assert _lost(mostly_whole, [float(n) for n in range(1, 301)]) is None


def test_whole_values_that_repeat_are_no_evidence():
    """Half of the amounts are whole. In many rows these repeat, so only 50 of the baseline's 1,050 different values are
    whole; in a small load every second one is."""
    whole = [float(n % 50 + 1) for n in range(1000)]
    baseline = [n + 0.37 for n in range(1000)] + whole
    assert _lost(baseline, whole[:30] + [n + 0.21 for n in range(30)]) is None
    assert _lost(baseline, whole[:7]) is None
    assert _lost(baseline, whole[:300]) == "300 of 300 values are whole numbers, in the baseline 1000 of 2000"


def test_codes_without_their_zeros():
    codes = [f"{n * 317 % 100000:05d}" for n in range(1, 301)]
    short = [str(int(code)) for code in codes]
    assert lost_zeros(short, ["05d"], 300) == ("31 of 300 different codes have fewer than 5 digits (e.g. '1268'), "
                                               "in the baseline 0 of 300")
    assert lost_zeros(codes, ["05d"], 300) is None
    assert lost_zeros(short, ["d", "05d"], 300) is None                          # nothing says that these had zeros
    assert lost_zeros([*codes, "917"], ["05d"], 300) is None                     # one slip of the pen
