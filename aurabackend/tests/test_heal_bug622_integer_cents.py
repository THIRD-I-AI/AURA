"""BUG-622: a unit change in integer cents on a two-decimal money column.

A vendor that switches an `amount` column from dollars (19.99) to whole cents (1999) is the most common real
unit fault. Two things used to hold every such batch:

* the restore check re-applied the fault in binary floats, and 35.7 * 100 is 3570.0000000000005, so a tenth to a
  third of the cent values of an ordinary column "did not restore exactly" and one failure voided the column;
* the scale must be pinned down by the batch (no neighbouring factor x0.8 or x1.25 may fit as well as x100), which
  a few hundred rows of a wide column cannot do. That is a property of the data, not a bug: it is stated, tested
  here, and the batch is held with the reason.

Real DriftDetector, RecoveryLoop, RepairCanary, /uasr/heal handler and SQLite DB; no lifespan, no network (the LLM
proposal path is stubbed)."""
from __future__ import annotations

import asyncio
import copy
import os
import random
import tempfile
import uuid

import pytest
from starlette.requests import Request

import metadata_store.db as _metadata_db
from uasr import service
from uasr.actuator_agent import _restore_scaled, restore_scaled
from uasr.db import get_session_factory, init_uasr_db
from uasr.drift_detector import DriftDetector
from uasr.models import BatchPayload
from uasr.recovery_loop import RecoveryLoop, RecoveryLoopConfig
from uasr.repair_canary import RepairCanary

SCHEMA = {"order_id": "int", "amount": "float"}


@pytest.fixture(scope="module", autouse=True)
def _isolated_metadata_db():
    original = (_metadata_db.DATABASE_URL, _metadata_db._engine, _metadata_db._session_factory)
    path = os.path.join(tempfile.gettempdir(), f"aura_bug622_{uuid.uuid4().hex[:8]}.db")
    _metadata_db.DATABASE_URL = f"sqlite+aiosqlite:///{path}"
    _metadata_db._engine = None
    _metadata_db._session_factory = None
    yield
    leaked = _metadata_db._engine  # BUG-008: dispose before restoring, or pytest hangs at exit
    if leaked is not None:
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(leaked.dispose())
        finally:
            loop.close()
    _metadata_db.DATABASE_URL, _metadata_db._engine, _metadata_db._session_factory = original
    try:
        os.remove(path)
    except OSError:
        pass  # a pooled SQLite handle can still hold the file on Windows; a leftover temp file is harmless


@pytest.fixture(autouse=True)
async def _uasr(monkeypatch):
    await init_uasr_db()
    detector = DriftDetector()
    monkeypatch.setattr(service, "_detector", detector)
    monkeypatch.setattr(service, "_loop", RecoveryLoop(detector=detector, config=RecoveryLoopConfig()))
    monkeypatch.setattr(service, "_canary", RepairCanary(3))
    monkeypatch.setattr(service, "_mapek_worker", None)
    monkeypatch.setattr(service, "_SHARED_SHIM_REGISTRY", False)
    yield


def _request() -> Request:
    return Request({"type": "http", "method": "POST", "headers": [], "query_string": b"", "path": "/x"})


def _amounts(n: int, seed: int) -> list:
    """The demo feed's amount column: lognormal, two decimals."""
    rnd = random.Random(seed)
    return [round(rnd.lognormvariate(3.6, 0.6), 2) for _ in range(n)]


def _rows(amounts: list, first_id: int) -> list:
    return [{"order_id": first_id + i, "amount": a} for i, a in enumerate(amounts)]


def _cents(amount: float) -> int:
    return int(round(amount * 100))


def _narrow_amounts(n: int, seed: int) -> list:
    """A narrow, high column (about 100 +- 8, clipped to 85..120): above 64 and below 128 the float product
    of a two-decimal amount and 100 is exact for every value, so the float route restores all of its cents."""
    rnd = random.Random(seed)
    return [round(min(max(rnd.gauss(100, 8), 85.0), 120.0), 2) for _ in range(n)]


async def _heal(baseline_n: int, batch_rows: list, mode: str = "auto_heal_proven", baseline: list = None) -> dict:
    source = f"src_{uuid.uuid4().hex[:8]}"
    service._detector.register_baseline(source, BatchPayload(
        source_id=source, columns=list(SCHEMA), rows=_rows(baseline or _amounts(baseline_n, 1), 0)))
    req = service.IngestRequest(source_id=source, rows=copy.deepcopy(batch_rows), mode=mode)
    async with get_session_factory()() as db:
        return await service.heal_batch(req, _request(), db=db)


# ── the exact restore ────────────────────────────────────────────────────────────────────────

def test_cents_restore_to_the_dollars_they_were_in_decimal_arithmetic():
    amounts = _amounts(600, 7)
    cents = [_cents(a) for a in amounts]
    float_route_failures = [c for c in cents if _restore_scaled(c, 2) is None]
    assert len(float_route_failures) > 0.05 * len(cents), "the premise: the float round trip refuses many cents"
    restored = [restore_scaled(c, 2, "float", 2) for c in cents]
    assert restored == amounts and all(type(r) is float for r in restored)
    assert restore_scaled(-1999, 2, "float", 2) == -19.99 and restore_scaled(3570, 2, "float", 2) == 35.7


def test_a_value_the_columns_precision_does_not_allow_is_not_restored():
    assert restore_scaled(1999.5, 2, "float", 2) is None      # 19.995 has three decimals
    assert restore_scaled(199.95, 2, "float", 2) is None      # 1.9995 has four
    assert restore_scaled(1999, 2, "int", 0) is None          # an integer column holds whole numbers
    assert restore_scaled(10 ** 20 + 1, 2, "float", 2) is None  # no float holds it exactly


def test_a_column_that_carries_full_float_digits_gets_no_decimal_restoration():
    # BUG-577: with no recorded precision the original is unknown, and picking the short decimal is a guess.
    assert restore_scaled(1999, 2, "float", None) is None


def test_a_factor_that_is_not_a_power_of_ten_leaves_values_that_do_not_restore():
    # x7 on two-decimal amounts: dividing by 10 gives three decimals for most values, so the column is voided.
    sevens = [round(a * 7, 2) for a in _amounts(300, 3)]
    assert any(restore_scaled(v, 1, "float", 2) is None for v in sevens)


# ── through /uasr/heal ───────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("mode", ["auto_heal_proven", "quarantine_only"])
async def test_a_large_cents_batch_is_held_as_sent_and_the_unit_repair_is_proposed_never_applied(mode):
    # Whole units restore exactly, but an exchange rate rounded to whole units looks the same (see the rate
    # sweep in the registry), so the restoration is a proposal for a person, in either mode.
    sent = _rows([_cents(a) for a in _amounts(2000, 5)], 1000)
    out = await _heal(1000, sent, mode=mode)
    assert out["rows"] == [] and out["healed"] is False and out["repairs"] == []
    assert [q["row"] for q in sorted(out["quarantined_rows"], key=lambda q: q["index"])] == sent  # nothing changed
    proposal, = out["proposed_repairs"]
    assert (proposal["type"], proposal["column"]) == ("rescale", "amount")
    assert proposal["proof"]["factor"] == 100.0 and proposal["proof"]["rate_not_excluded"] is True
    assert "proposed (see proposed_repairs) and not applied" in out["quarantined_rows"][0]["reason"]


async def test_floats_that_are_a_unit_change_by_a_float_multiplication_are_still_repaired():
    # The float route is untouched: values a float multiplication made (19.99 * 100) restore and are applied.
    truth = _amounts(1500, 6)
    out = await _heal(1000, _rows([a * 100 for a in truth], 1000))
    assert out["healed"] is True and [(r["type"], r["column"]) for r in out["repairs"]] == [("rescale", "amount")]
    assert [r["amount"] for r in out["rows"]] == truth and out["proposed_repairs"] == []


@pytest.mark.parametrize("as_float", [False, True], ids=["ints", "whole floats"])
@pytest.mark.parametrize("mode", ["auto_heal_proven", "quarantine_only"])
async def test_cents_that_all_restore_in_binary_floats_are_still_only_proposed(mode, as_float):
    # The float route alone cannot tell these from an exchange rate rounded to whole units: its exact restore is
    # vacuous for whole numbers, so it must not be the way a whole-unit batch gets applied. A float64 column
    # writes its cents as 8555.0, which is the same data.
    sent_amounts = _narrow_amounts(60, 4)
    cents = [float(_cents(a)) if as_float else _cents(a) for a in sent_amounts]
    assert all(_restore_scaled(c, 2) is not None for c in cents), "the premise: the float route restores every cent value"
    sent = _rows(cents, 1000)
    out = await _heal(1000, sent, mode=mode, baseline=_narrow_amounts(1000, 9))
    assert out["rows"] == [] and out["healed"] is False and out["repairs"] == []
    assert [q["row"] for q in sorted(out["quarantined_rows"], key=lambda q: q["index"])] == sent
    proposal, = out["proposed_repairs"]
    assert (proposal["type"], proposal["column"], proposal["proof"]["rate_not_excluded"]) == ("rescale", "amount", True)


@pytest.mark.parametrize("rate", [0.98, 1.02])
@pytest.mark.parametrize("seed", [1, 2, 3, 4])
async def test_an_exchange_rate_near_one_never_gets_its_rows_returned(rate, seed):
    # Whole numbers after a conversion at 0.98 or 1.02 restore "exactly" by 100 and fit the baseline within noise.
    # Nothing can prove them apart from a unit change, so nothing may be applied.
    sent = _rows([int(round(a * rate * 100)) for a in _narrow_amounts(80, seed)], 1000)
    out = await _heal(1000, sent, baseline=_narrow_amounts(1000, 9))
    assert out["rows"] == [] and out["repairs"] == [] and out["healed"] is False
    assert all(q["row"] == sent[q["index"]] for q in out["quarantined_rows"]) and len(out["quarantined_rows"]) == 80


def _heights(n: int, seed: int) -> list:
    """A measurement recorded to one decimal, wide enough that a 5% factor hides in it."""
    rnd = random.Random(seed)
    return [round(rnd.gauss(2800.0, 392.0), 1) for _ in range(n)]


@pytest.mark.parametrize("factor", [10, 1000])
async def test_whole_numbers_are_only_proposed_however_many_zeros_they_end_in(factor):
    # A one-decimal height sent x10 is whole numbers, which any rounded conversion gives too. Sent x1000 each one ends in
    # 00, and that is what a conversion rounded to hundreds gives (BUG-664).
    sent = _rows([int(round(h * factor)) for h in _heights(184, 178)], 1000)  # as an integer column writes them
    out = await _heal(900, sent, baseline=_heights(900, 100))
    assert out["rows"] == [] and out["repairs"] == [] and out["healed"] is False
    assert [p["proof"]["factor"] for p in out["proposed_repairs"]] == [float(factor)]


def _forties(n: int, seed: int) -> list:
    """Two-decimal amounts around 40, whose float products with 100 are not all whole."""
    rnd = random.Random(seed)
    return [round(rnd.gauss(40, 5), 2) for _ in range(n)]


async def test_a_conversion_made_before_the_unit_change_comes_back_as_the_converted_amounts():
    # The limit the quickstart states. The digits prove the multiplication and cannot know the currency: money is
    # converted and rounded to cents first, and then every value restores exactly.
    converted = [round(a * 0.98, 2) for a in _forties(300, 4)]
    out = await _heal(1000, _rows([a * 100 for a in converted], 1000), baseline=_forties(1000, 9))
    assert out["healed"] is True and [r["amount"] for r in out["rows"]] == converted

    # It is the detector's limit, not the repair's: with no unit change at all the same amounts pass as clean.
    out = await _heal(1000, _rows(converted, 1000), baseline=_forties(1000, 9))
    assert out["healed"] is True and out["repairs"] == [] and out["alerts"] == [] and len(out["rows"]) == 300


async def test_a_small_cents_batch_is_held_with_the_reason_because_the_scale_is_not_pinned():
    # 120 rows of a wide lognormal column cannot tell x100 from x80 or x125: the factors fit alike.
    sent = _rows([_cents(a) for a in _amounts(120, 5)], 1000)
    out = await _heal(400, sent)
    assert out["rows"] == [] and out["repairs"] == [] and len(out["quarantined_rows"]) == 120
    assert "do not pin the scale down" in out["quarantined_rows"][0]["reason"]
    assert all(q["row"] == sent[q["index"]] for q in out["quarantined_rows"])


@pytest.mark.parametrize("seed", [11, 12, 13])
async def test_an_exchange_rate_in_minor_units_is_never_restored_as_cents(seed):
    # USD dollars become EUR cents at 0.8: whole numbers, 100 times the dollars times 0.8. No power of ten explains
    # them, so a restoration by 100 would return values 20% too small. They must be held, however many rows there are.
    sent = _rows([int(round(a * 0.8 * 100)) for a in _amounts(2000, seed)], 1000)
    out = await _heal(1000, sent)
    assert out["rows"] == [] and not any(r["type"] == "rescale" for r in out["repairs"])
    assert len(out["quarantined_rows"]) == 2000 and all(q["row"] == sent[q["index"]] for q in out["quarantined_rows"])


# ── what an exact restore does not prove ─────────────────────────────────────────────────────

def _applied(out: dict) -> list:
    return [r for r in out["repairs"] if r["type"] == "rescale"]


async def test_one_noisy_float_says_nothing_about_the_whole_numbers_beside_it():
    # One row of a join was multiplied in floats (19.99 * 100 is 1998.9999999999998) and the rest are cents converted at
    # 0.98. The noisy row alone made the batch "not whole units", and 1,999 converted amounts came back as dollars.
    rows = _rows([int(round(a * 98)) for a in _amounts(2000, 21)], 5000)
    rows[7]["amount"] = 19.99 * 100
    out = await _heal(1000, rows)
    assert _applied(out) == [] and out["rows"] == [] and len(out["quarantined_rows"]) == 2000


def _quiet_amounts(n: int, seed: int) -> list:
    """Two-decimal amounts between 85 and 120, whose float products with 100 are all whole, and a few larger ones."""
    return _narrow_amounts(n, seed) + [128.07, 129.42, 130.55]


async def test_one_noisy_float_says_nothing_even_where_no_other_row_could_have_been_noisy():
    # The rows are converted at 0.98 and rounded to cents, and 128.07 * 100 is 12806.999999999998. Every converted amount
    # is one that the multiplication explains too, because between 85 and 120 it leaves no trace at all.
    rows = _rows([int(round(a * 98)) for a in _narrow_amounts(60, 4)] + [128.07 * 100], 5000)
    assert all(_restore_scaled(r["amount"], 2) is not None for r in rows), "the premise"
    out = await _heal(1000, rows, baseline=_quiet_amounts(1000, 9))
    assert _applied(out) == [] and out["rows"] == [] and len(out["quarantined_rows"]) == 61


@pytest.mark.parametrize("noisy, applied", [(9, False), (10, True)])
async def test_ten_rows_with_the_digits_of_a_multiplication_prove_it_and_nine_do_not(noisy, applied):
    amounts = [a for a in _amounts(4000, 22) if a * 100 == round(a * 100)][:1500]
    amounts += [a for a in _amounts(4000, 23) if a * 100 != round(a * 100)][:noisy]
    out = await _heal(1000, _rows([a * 100 for a in amounts], 5000))
    if applied:
        assert [r["amount"] for r in out["rows"]] == amounts and len(_applied(out)) == 1
    else:
        assert out["rows"] == [] and [p["proof"]["factor"] for p in out["proposed_repairs"]] == [100.0]


async def test_rows_the_multiplication_does_not_explain_keep_the_others_from_proving_it():
    # Most rows were multiplied in floats, and a hundred are amounts converted at 0.98 and rounded to cents. 3570 is one
    # of those: 35.7 * 100 is 3570.0000000000005.
    amounts = _amounts(2000, 22)
    out = await _heal(1000, _rows([a * 100 for a in amounts[100:]] + [round(a * 98) for a in amounts[:100]], 5000))
    assert out["rows"] == [] and [p["proof"]["factor"] for p in out["proposed_repairs"]] == [100.0]


async def test_a_float_multiplication_beside_a_few_plain_whole_numbers_is_still_repaired():
    # 250.0 is what 2.5 * 100 gives, so a whole number is no argument against the multiplication.
    amounts = _amounts(2000, 22)
    out = await _heal(1000, _rows([a * 100 for a in amounts], 5000))
    assert [r["proof"].get("rate_not_excluded") for r in _applied(out)] == [None]
    assert [r["amount"] for r in out["rows"]] == amounts


def _round_salaries(n: int, seed: int) -> list:
    """Whole dollars in thousands, 40,000 to about 200,000: every value ends in 000."""
    rnd = random.Random(seed)
    return [1000 * max(40, round(rnd.lognormvariate(4.4, 0.3))) for _ in range(n)]


@pytest.mark.parametrize("rate, rows", [(9.8, 300), (9.8, 2000), (9.87, 300), (10.3, 300), (98, 300), (102, 300)])
async def test_a_conversion_of_round_numbers_is_never_applied_as_a_unit_change(rate, rows):
    # 94,000 at 9.8 is 921,200, which divides exactly by ten: whole, and not a salary (BUG-658). It is proposed, so that
    # a person says whether the feed changed currency.
    sent = _rows([int(round(s * rate)) for s in _round_salaries(rows, 23)], 5000)
    out = await _heal(1000, sent, baseline=_round_salaries(1000, 24))
    assert _applied(out) == [] and out["rows"] == [] and len(out["quarantined_rows"]) == rows


def _whole_prices(n: int, seed: int) -> list:
    rnd = random.Random(seed)
    return [max(20, round(rnd.gauss(150, 25))) for _ in range(n)]


@pytest.mark.parametrize("rate", [95, 100, 104, 107])
async def test_prices_rounded_to_hundreds_after_a_conversion_are_never_applied_as_a_unit_change(rate):
    # $126 at 104 yen is 13,104, and a yen price list says 13,100: divided by 100 that is a whole $131 (BUG-664). At a
    # rate of exactly 100 the numbers are the same as cents, which is why no batch can tell.
    sent = _rows([100 * round(p * rate / 100) for p in _whole_prices(300, 23)], 5000)
    out = await _heal(1000, sent, baseline=_whole_prices(1000, 24))
    assert _applied(out) == [] and out["rows"] == [] and len(out["quarantined_rows"]) == 300


@pytest.mark.parametrize("factor", [10, 100, 1000])
async def test_whole_numbers_in_a_smaller_unit_are_proposed(factor):
    out = await _heal(1000, _rows([s * factor for s in _round_salaries(2000, 23)], 5000), baseline=_round_salaries(1000, 24))
    assert out["rows"] == [] and out["repairs"] == []
    assert [p["proof"]["factor"] for p in out["proposed_repairs"]] == [float(factor)]


@pytest.mark.parametrize("rate", [1.0, 0.98, 1.02])
@pytest.mark.parametrize("rows", [300, 2000])
async def test_dollars_sent_in_whole_thousands_are_proposed_and_never_applied(rate, rows):
    # The other direction (BUG-635): 92 restores to 92,000 whether it was 92,000 dollars or 94,000 at 0.98.
    sent = _rows([round(s * rate / 1000) for s in _round_salaries(rows, 23)], 5000)
    out = await _heal(1000, sent, baseline=_round_salaries(1000, 24))
    assert _applied(out) == [] and out["rows"] == [] and len(out["quarantined_rows"]) == rows
    if rate == 1.0:
        assert [p["proof"]["factor"] for p in out["proposed_repairs"]] == [0.001]


@pytest.mark.parametrize("sd, factor, read_as", [(2, 10, 10.0), (3.7, 1055.06, 1000.0)], ids=["mm for cm", "J for BTU"])
@pytest.mark.parametrize("seed", [6, 27])
async def test_a_column_with_full_digits_is_rescaled_only_with_a_person(sd, factor, read_as, seed):
    # A value that uses all its digits restores exactly whatever it was multiplied by, so 40 energies converted from
    # BTU to joules pass for thousandths of a BTU, 5.5% too large (BUG-661).
    rnd = random.Random(seed)
    baseline = [rnd.gauss(37, sd) for _ in range(1000)]
    out = await _heal(1000, _rows([rnd.gauss(37, sd) * factor for _ in range(40)], 5000), baseline=baseline)
    assert _applied(out) == [] and out["rows"] == [] and len(out["quarantined_rows"]) == 40
    assert [p["proof"]["factor"] for p in out["proposed_repairs"]] == [read_as]


@pytest.mark.parametrize("seed", [25, 26, 27])
async def test_a_row_still_in_the_old_unit_is_held_and_not_divided_too(seed):
    # Changeover day: 1,980 rows were multiplied and 20 whole-dollar rows were not. 42.0 divides to 0.42 as exactly as
    # 4200.0 does to 42.0, but as sent it is an ordinary amount, and divided it is less than the column ever held.
    amounts = _amounts(1980, seed)
    old = [float(v) for v in range(30, 50)]
    out = await _heal(1000, _rows([a * 100 for a in amounts] + old, 5000))
    assert [r["proof"]["factor"] for r in _applied(out)] == [100.0]
    held = {q["row"]["amount"]: q["reason"] for q in out["quarantined_rows"]}
    assert held.keys() >= set(old) and all("ordinary value" in held[v] for v in old)
    truth = dict(enumerate(amounts, 5000))
    assert all(r["amount"] == truth[r["order_id"]] for r in out["rows"])
    # A true amount below the baseline's smallest reads both ways too, and is held with them: a handful in 1,980.
    assert len(out["rows"]) >= 1970


async def test_a_new_largest_value_sent_in_a_much_larger_unit_is_restored():
    # In a column that starts at 0 every value sent ten thousand times smaller lies in the baseline's range. That does not
    # make 0.0041 an ordinary value of it, so 41 is a new largest value and not a row that was never converted.
    def column(n, seed):
        rnd = random.Random(seed)
        return [round(max(0.0, rnd.gauss(10, 8)), 2) for _ in range(n)]

    baseline, truth = column(1000, 32), column(2000, 33)
    assert max(truth) > max(baseline)
    out = await _heal(1000, _rows([v / 10_000 for v in truth], 5000), baseline=baseline)
    assert [r["proof"]["factor"] for r in _applied(out)] == [0.0001]
    assert [r["amount"] for r in out["rows"]] == truth


@pytest.mark.parametrize("size", [20, 40, 80])
async def test_a_column_with_full_digits_is_not_restored_from_values_that_lost_them(size):
    # Thousandths of a degree as integers: 36.84129731003271 arrives as 36841, and 36.841 is not what was measured.
    rnd = random.Random(26)
    baseline = [rnd.gauss(37, 0.4) for _ in range(1000)]
    for seed in range(5):
        rnd = random.Random(100 + seed)
        out = await _heal(1000, _rows([round(rnd.gauss(37, 0.4) * 1000) for _ in range(size)], 5000), baseline=baseline)
        assert _applied(out) == [] and out["rows"] == [], (size, seed)


@pytest.mark.parametrize("long, proposed", [(0.02, True), (0.5, False), (1.0, False)],
                         ids=["1 value in 50", "1 value in 2", "every value"])
async def test_only_a_column_whose_values_are_usually_long_shows_that_digits_were_lost(long, proposed):
    # A computed amount carries a float's full digits now and then, so 40 rows without one have lost nothing. To say that
    # they had left the batch held with nobody asked, and an approval would not have helped.
    def column(n, seed):
        rnd = random.Random(seed)
        return [v if rnd.random() < long else round(v, 1) for v in (rnd.gauss(37, 0.4) for _ in range(n))]

    baseline, sent = column(1000, 26), [round(random.Random(s).gauss(37, 0.4), 1) * 1000 for s in range(40)]
    out = await _heal(1000, _rows(sent, 5000), baseline=baseline)
    assert _applied(out) == [] and out["rows"] == [] and len(out["quarantined_rows"]) == 40
    assert [p["proof"]["factor"] for p in out["proposed_repairs"]] == ([1000.0] if proposed else [])
    assert ("digits were lost" in out["quarantined_rows"][0]["reason"]) is not proposed


async def test_a_new_extreme_of_a_column_centred_on_zero_is_restored():
    # What such a column usually holds is as large as its spread, not as its mean.
    def column(n, seed):
        rnd = random.Random(seed)
        return [round(rnd.gauss(0, 10), 2) for _ in range(n)]

    baseline, truth = column(1000, 32), column(4000, 33)
    assert max(truth) > max(baseline) or min(truth) < min(baseline)
    out = await _heal(1000, _rows([v / 10_000 for v in truth], 5000), baseline=baseline)
    assert [r["amount"] for r in out["rows"]] == truth


@pytest.mark.parametrize("power, places", [(1, 1), (-2, 4)], ids=["in tenths", "in hundreds"])
async def test_decimals_that_rounding_leaves_are_not_the_digits_of_a_multiplication(power, places):
    # 41.29 sent in tenths is 412.9 and sent in hundreds 0.4129, and a conversion rounded to as many places gives such
    # values just as well. One in seven of them the multiplication would not have given; those are left out here, because
    # they alone would keep the batch from being repaired.
    sent = [round(a * 0.99 * 10 ** power, places) for a in _amounts(4000, 4)]
    sent = [v for v in sent if _restore_scaled(v, power) == restore_scaled(v, power, "float", 2)][:2000]
    out = await _heal(1000, _rows(sent, 5000))
    assert out["rows"] == [] and [p["proof"]["factor"] for p in out["proposed_repairs"]] == [10.0 ** power]


async def test_a_value_the_proven_factor_leaves_out_of_range_is_held_alone():
    truth = _forties(2000, 7)
    sent = [a * 100 for a in truth[:-1]] + [12_000]  # restores exactly, to 120, and the column ends at 60
    out = await _heal(1000, _rows(sent, 5000), baseline=_forties(1000, 8))
    [held], [repair] = out["quarantined_rows"], _applied(out)
    assert held["index"] == 1999 and "still outside the baseline range" in held["reason"]
    assert [r["amount"] for r in out["rows"]] == truth[:-1] and repair["proof"]["rows_quarantined"] == 1


async def test_an_approval_does_not_bring_back_digits_that_were_lost():
    # It answers which unit the feed is in, not what was measured.
    def degrees(seed, as_sent):
        rnd = random.Random(seed)
        sent = [as_sent(rnd.gauss(37, 0.4) * 1000) for _ in range(100)]
        return [v for v in sent if restore_scaled(v, 3, "float") is not None][:40]  # those that only one float gives

    rnd = random.Random(26)
    source = f"bug622_{uuid.uuid4().hex[:8]}"
    service._detector.register_baseline(source, BatchPayload(
        source_id=source, columns=list(SCHEMA), rows=_rows([rnd.gauss(37, 0.4) for _ in range(1000)], 0)))

    async def heal(values):
        async with get_session_factory()() as db:
            return await service.heal_batch(service.IngestRequest(source_id=source, rows=_rows(values, 5000)), _request(), db=db)

    [proposal] = (await heal(degrees(1, float)))["proposed_repairs"]
    async with get_session_factory()() as db:
        await service.approve_proposal(
            proposal["proposal_id"], service.ProposalApprovalRequest(approver="ops"), _request(), db=db)
    assert len((await heal(degrees(2, float)))["rows"]) == 40
    rounded = await heal(degrees(3, round))
    assert rounded["rows"] == [] and "digits were lost" in rounded["quarantined_rows"][0]["reason"]
