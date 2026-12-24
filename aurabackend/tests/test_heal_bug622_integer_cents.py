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


@pytest.mark.parametrize("factor, proposed", [(10, True), (1000, False)])
async def test_the_exact_restore_is_evidence_only_past_the_columns_precision(factor, proposed):
    # A one-decimal height sent x10 is whole numbers, and any rate rounded to whole units gives those too, so the
    # repair is proposed. Sent x1000 each value must be a multiple of 100 to restore at one decimal, which such a
    # rate misses 99 times in 100 where the heights are not round numbers: the restore is evidence there, and the
    # repair is applied.
    truth = _heights(184, 178)
    sent = _rows([int(round(h * factor)) for h in truth], 1000)  # whole numbers, as an integer column writes them
    out = await _heal(900, sent, baseline=_heights(900, 100))
    if proposed:
        assert out["rows"] == [] and out["repairs"] == [] and out["healed"] is False
        assert [p["proof"]["factor"] for p in out["proposed_repairs"]] == [10.0]
    else:
        assert out["healed"] is True, out.get("reason")
        assert [r["amount"] for r in out["rows"]] == truth and out["proposed_repairs"] == []


def _forties(n: int, seed: int) -> list:
    """Two-decimal amounts around 40, whose float products with 100 are not all whole."""
    rnd = random.Random(seed)
    return [round(rnd.gauss(40, 5), 2) for _ in range(n)]


@pytest.mark.parametrize("multiply", [lambda a: a * 100, lambda a: int(round(a * 1000))], ids=["floats x100", "mills x1000"])
async def test_a_conversion_made_before_the_unit_change_comes_back_as_the_converted_amounts(multiply):
    # The limit the quickstart states. Both routes prove the multiplication, and neither can know the currency: money
    # is converted and rounded to cents first, and then every value restores exactly.
    converted = [round(a * 0.98, 2) for a in _forties(300, 4)]
    out = await _heal(1000, _rows([multiply(a) for a in converted], 1000), baseline=_forties(1000, 9))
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


# Few real columns are round without exception, so the baseline is tried with odd values among its thousand too.
_ODD = pytest.mark.parametrize("odd", [[], [83_257], [83_250, 61_490, 118_020]], ids=["all round", "one odd", "three odd"])


@_ODD
@pytest.mark.parametrize("rate, rows", [(9.8, 300), (9.8, 2000), (9.87, 300), (10.3, 300), (98, 300), (102, 300)])
async def test_a_conversion_of_round_numbers_is_never_applied_as_a_unit_change(rate, rows, odd):
    # 94,000 at 9.8 is 921,200, which divides exactly by ten: whole, and not a salary. Only how round the column's
    # numbers are shows it. It is proposed, so that a person says whether the feed changed currency.
    sent = _rows([int(round(s * rate)) for s in _round_salaries(rows, 23)], 5000)
    out = await _heal(1000, sent, baseline=_round_salaries(1000, 24) + odd)
    assert _applied(out) == [] and out["rows"] == [] and len(out["quarantined_rows"]) == rows


@_ODD
@pytest.mark.parametrize("factor", [10, 100, 1000])
async def test_round_numbers_in_a_smaller_unit_are_repaired_because_they_stay_as_round(factor, odd):
    salaries = _round_salaries(2000, 23) + odd
    out = await _heal(1000, _rows([s * factor for s in salaries], 5000), baseline=_round_salaries(1000, 24))
    assert [r["proof"]["factor"] for r in _applied(out)] == [float(factor)] and out["healed"] is True
    assert [r["amount"] for r in out["rows"]] == salaries


def test_a_column_remembers_how_round_its_numbers_are():
    def shares(values):
        batch = BatchPayload(source_id="s", columns=["v"], rows=[{"v": v} for v in values])
        return DriftDetector().snapshot_distributions(batch)["v"].round_shares

    thousands = shares(_round_salaries(1000, 24) + [83_257])
    assert thousands[125] > 0.98 and thousands[8] > 0.98     # one odd value does not hide what the others are
    assert max(thousands.values()) < 1                       # and no sample shows that there never is one
    quarters = shares([0.25 * n for n in range(1, 400)])     # counted in cents
    assert quarters.keys() == {5, 25} and quarters[25] > 0.95
    assert max(shares([1e12 * n for n in range(1, 400)])) == 5 ** 12
    assert shares(_amounts(1000, 24)) == {}                  # cents of any value
    assert shares([0, 0, 0]) == {}                           # zero is as round as anything
    assert shares([random.Random(1).gauss(0, 1) for _ in range(50)]) is None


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
