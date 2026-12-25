"""What a person decides on in the repair queue, and what a decision does.

BUG-644: a waiting repair did not say what it does to the data; some change nothing and could be "approved".
BUG-653: every faulty batch filed a copy of the same repair, and approving the copies ran it once per copy.
BUG-654, BUG-655: the templates turned "false" into True, cut decimals and paired renamed columns by position."""
from __future__ import annotations

import asyncio
import copy
import os
import random
import sys
import tempfile
import uuid

import pytest
from fastapi import HTTPException
from starlette.requests import Request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import metadata_store.db as _metadata_db  # noqa: E402
from uasr import service  # noqa: E402
from uasr.actuator_agent import SynthesisActuatorAgent  # noqa: E402
from uasr.db import get_session_factory, init_uasr_db  # noqa: E402
from uasr.mapek_worker import MAPEKConfig, MAPEKWorker  # noqa: E402
from uasr.models import (  # noqa: E402
    BatchPayload,
    DiagnosisResult,
    DriftDetectionResult,
    DriftEvent,
    DriftType,
    RecoveryLoopResult,
    RecoveryRecord,
    RecoveryStatus,
    ShimResult,
    shim_effect,
)
from uasr.recovery_loop import RecoveryLoop  # noqa: E402
from uasr.recovery_persistence import persist_recovery_row  # noqa: E402
from uasr.reflector_agent import _what_changed  # noqa: E402

NOTHING = ("Changes nothing: AURA has no repair for {}. Fix the data at its source, "
           "or register it as the new baseline if it is right.")
KL = {"threshold_zeta": 0.15, "affected_columns": ["v"]}


@pytest.fixture(scope="module", autouse=True)
def _isolated_metadata_db():
    original = (_metadata_db.DATABASE_URL, _metadata_db._engine, _metadata_db._session_factory)
    tmp_path = os.path.join(tempfile.gettempdir(), f"aura_uasr_queue_{uuid.uuid4().hex[:8]}.db")
    _metadata_db.DATABASE_URL = f"sqlite+aiosqlite:///{tmp_path}"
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
        os.remove(tmp_path)
    except OSError:
        pass


@pytest.fixture(autouse=True)
async def _tables():
    await init_uasr_db()
    yield


def _request() -> Request:
    return Request({"type": "http", "method": "POST", "headers": [], "query_string": b"", "path": "/x"})


def _shim(drift_type: str, vector: dict) -> str:
    agent, diagnosis = SynthesisActuatorAgent(), DiagnosisResult(drift_event_id="e", root_cause="r")
    return agent._template_shim(drift_type, vector, diagnosis) or agent._fallback_shim(drift_type, diagnosis)


def _run(code: str, rows: list) -> list:
    return RecoveryLoop._sandbox_execute(code, rows)


# ── the templates say what they do ─────────────────────────────────────────

@pytest.mark.parametrize("drift_type,vector,effect,row,after", [
    ("schema", {"type": "schema_change", "added": ["b", "a"], "removed": []},
     "Removes the new columns 'a' and 'b' from every row.", {"a": 1, "b": 2, "c": 3}, {"c": 3}),
    ("schema", {"type": "schema_change", "added": [], "removed": ["v"]},
     "Adds the missing column 'v' to every row, empty.", {"a": 1}, {"a": 1, "v": None}),
    ("schema", {"type": "schema_change", "added": ["amt"], "removed": ["amount"]},
     "Renames 'amt' to 'amount'. The values do not prove that they are the same column.", {"amt": 1}, {"amount": 1}),
    ("schema", {"type": "type_change", "old_types": {"v": "int64"}, "new_types": {"v": "str"}},
     "Turns 'v' into a whole number. A value that cannot be converted without loss becomes empty.",
     {"v": "12"}, {"v": 12}),
    ("statistical", {**KL, "max_kl": 2.0, "col_stats": {"v": {"baseline_mean": 10.0, "batch_mean": 20.1}}},
     "Divides 'v' by 2. The factor is a guess from the average of one batch: check it with whoever sends the data.",
     {"v": 21.0}, {"v": 10.5}),
    ("statistical", {**KL, "max_kl": 2.0, "col_stats": {"v": {"baseline_mean": 10.0, "batch_mean": 0.1}}},
     "Multiplies 'v' by 100. The factor is a guess from the average of one batch: check it with whoever sends the data.",
     {"v": 0.25}, {"v": 25.0}),
    ("statistical", {**KL, "max_kl": 2.0,
                     "col_stats": {"v": {"baseline_mean": 10.0, "batch_mean": 10.5, "baseline_std": 1.0}}},
     "Cuts off extreme values: 'v' never goes below 7 or above 13. A value outside becomes the limit.",
     {"v": 99.0}, {"v": 13.0}),
    ("statistical", {**KL, "max_kl": 0.2}, NOTHING.format("the shift in column 'v'"), {"v": 9}, {"v": 9}),
    ("semantic", {}, NOTHING.format("this kind of change"), {"v": 9}, {"v": 9}),
])
def test_a_template_says_what_it_does_and_does_that(drift_type, vector, effect, row, after):
    code = _shim(drift_type, vector)
    assert shim_effect(code) == effect
    assert _run(code, [row]) == [after]


def test_code_that_does_not_say_what_it_does_has_no_effect_text():
    assert shim_effect("def transform(rows):\n    return rows\n") is None and shim_effect(None) is None


def test_two_shims_for_the_same_fault_say_the_same_whatever_the_order_of_the_columns():
    # The detector lists columns from sets: their order changes from one start to the next.
    one, two = ({"type": "schema_change", "added": names, "removed": []} for names in (["a", "b"], ["b", "a"]))
    assert shim_effect(_shim("schema", one)) == shim_effect(_shim("schema", two))


# ── BUG-654: a cast that would lose something leaves the value empty ───────

@pytest.mark.parametrize("old_type,sent,cast", [
    ("bool", ["false", "True", "0", 1, "yes", None], [False, True, False, True, None, None]),
    ("int64", ["7", 6.0, "6.0", 6.7, "6.7", True, "9007199254740993", "x", None],
     [7, 6, 6, None, None, 1, 9007199254740993, None, None]),
    ("int64", [9007199254740991.0, 9007199254740992.0, 2.0048861245854505e18], [9007199254740991, None, None]),  # BUG-723
    ("float64", ["1.5", 2, "nan", float("inf"), "12 EUR", None], [1.5, 2.0, None, None, None, None]),
    ("str", [12, None], ["12", None]),
])
def test_a_type_cast_never_changes_a_value_in_silence(old_type, sent, cast):
    code = _shim("schema", {"type": "type_change", "old_types": {"v": old_type}, "new_types": {"v": "other"}})
    got = [r["v"] for r in _run(code, [{"v": v} for v in sent])]
    assert got == cast and [type(v) for v in got] == [type(v) for v in cast]


def test_an_approval_that_turns_numbers_into_text_says_that_lost_zeros_stay_lost():
    """BUG-722: a person who approves it for a ZIP code column gets '1917' for what was '01917'."""
    effect = shim_effect(_shim("schema", {"type": "type_change", "old_types": {"zip": "str"}, "new_types": {"zip": "int"}}))
    assert effect == ("Turns 'zip' into text. A value that cannot be converted without loss becomes empty. "
                      "A number is written as it arrived: zeros it has lost, as in 1917 for '01917', stay lost.")


# ── BUG-655: two lists of names do not say which belongs to which ──────────

@pytest.mark.parametrize("added,removed", [(["price", "area"], ["amount", "region"]), (["price"], ["amount", "region"])])
def test_replaced_columns_are_never_paired_by_position(added, removed):
    code = _shim("schema", {"type": "schema_change", "added": added, "removed": removed})
    assert shim_effect(code).startswith("Changes nothing: AURA has no repair for the missing columns 'amount' and 'region'")
    row = {name: i for i, name in enumerate(added)}
    assert _run(code, [row]) == [row]


# ── what is different about the batch, in words ────────────────────────────

@pytest.mark.parametrize("drift,text", [
    ({"drift_type": "schema", "drift_vector": {"type": "schema_change", "added": ["n"], "removed": ["a", "b"]}},
     "The data no longer has the columns 'a' and 'b'. The data has the new column 'n'."),
    ({"drift_type": "schema", "drift_vector": {"type": "type_change", "old_types": {"v": "int"}, "new_types": {"v": "str"}}},
     "The type of the values changed: 'v' from int to str."),
    # Said "Added: [], Removed: []. Likely a column rename in upstream migration."
    ({"drift_type": "schema", "drift_vector": {"type": "format_change"}},
     "The values of column 'v' are written in another format than in the baseline."),
    ({"drift_type": "statistical", "drift_vector": {"max_kl": 7.6084, "threshold_zeta": 0.15}},
     "The values of column 'v' are spread differently than in the baseline (shift score 7.61, limit 0.15)."),
    # Said "KL divergence (0.0000) slightly above threshold (0.1500). May be natural variation."
    ({"drift_type": "statistical", "drift_vector": {"type": "statistical", "rule": "rank_location"}},
     "The values of column 'v' as a whole have moved away from the baseline."),
    ({"drift_type": "semantic", "cosine_distance": 0.4181},
     "The batch as a whole no longer resembles the baseline (distance 0.42)."),
    ({"drift_type": "null_rate", "drift_vector": {"type": "null_rate"}, "details": "Null rate rose in column(s): v 0.0% -> 12.0%"},
     "Null rate rose in column(s): v 0.0% -> 12.0%"),
])
def test_the_diagnosis_says_what_changed(drift, text):
    assert _what_changed(DriftDetectionResult(source_id="s", batch_id="b", affected_columns=["v"], **drift)) == text


# ── the queue ──────────────────────────────────────────────────────────────

def _rows(n: int, seed: int) -> list:
    r = random.Random(seed)
    return [{"id": seed * 10_000 + i, "amount": round(r.gauss(40, 5), 2), "region": r.choice(["north", "south"])}
            for i in range(n)]


def _batch(source: str, rows: list) -> BatchPayload:
    return BatchPayload(source_id=source, columns=list(rows[0]), rows=rows)


def _source() -> str:
    source = f"queue_{uuid.uuid4().hex[:8]}"
    service._detector.register_baseline(source, _batch(source, _rows(600, 1)))
    return source


def _doubled(seed: int) -> list:
    return [{**r, "amount": round(r["amount"] * 2, 2)} for r in _rows(300, seed)]


async def _heal(source: str, rows: list, **kwargs) -> dict:
    async with get_session_factory()() as db:
        return await service.heal_batch(
            service.IngestRequest(source_id=source, rows=copy.deepcopy(rows), **kwargs), _request(), db=db)


async def _ingest(source: str, rows: list) -> dict:
    async with get_session_factory()() as db:
        return await service.ingest_batch(
            service.IngestRequest(source_id=source, rows=copy.deepcopy(rows)), _request(), db=db)


async def _waiting(source: str) -> list:
    async with get_session_factory()() as db:
        pending = (await service.pending_approvals(_request(), limit=500, db=db))["pending"]
    return [r for r in pending if r["source_id"] == source]


async def _record(recovery_id: str) -> RecoveryRecord:
    async with get_session_factory()() as db:
        return await db.get(RecoveryRecord, recovery_id)


async def _file(source: str, code: str) -> str:
    """A repair that already waits, as the version before this one filed it."""
    rec_id = f"q_{uuid.uuid4().hex[:8]}"
    async with get_session_factory()() as db:
        db.add(DriftEvent(id=rec_id + "_drift", source_id=source, drift_type="schema"))
        db.add(RecoveryRecord(id=rec_id, drift_event_id=rec_id + "_drift", source_id=source,
                              status=RecoveryStatus.PENDING_APPROVAL.value, shim_code=code))
        await db.commit()
    return rec_id


async def _approve(recovery_id: str) -> dict:
    async with get_session_factory()() as db:
        return await service.approve_recovery(
            recovery_id, service.ApprovalRequest(approver="ana"), _request(), db=db)


async def _reject(recovery_id: str) -> dict:
    async with get_session_factory()() as db:
        return await service.reject_recovery(
            recovery_id, service.RejectionRequest(approver="ana", reason="no"), _request(), db=db)


async def test_three_faulty_batches_wait_for_one_decision_and_the_repair_runs_once():
    source = _source()
    answers = [await _heal(source, _doubled(seed)) for seed in (2, 3, 4)]

    (item,) = await _waiting(source)
    assert item["effect"].startswith("Divides 'amount' by 2.") and item["changes_data"] is True
    assert item["validation_passed"] is None  # held without a test run, which the screens called "failed"
    # Every batch names the repair to decide on, and says that it was held.
    assert {a["recovery_id"] for a in answers} == {item["id"]}
    assert {a["status"] for a in answers} == {"pending_approval"} and all(a["rows"] == [] for a in answers)

    await _approve(item["id"])
    assert len(service._loop.get_deployed_shims(source)) == 1
    out = await _heal(source, _doubled(5))
    assert out["healed"] and [r["amount"] for r in out["rows"]] == [r["amount"] for r in _rows(300, 5)]
    assert await _waiting(source) == []


async def test_the_records_of_the_copies_say_where_the_decision_is():
    source = _source()
    first = (await _heal(source, _doubled(2)))["recovery_id"]
    event = (await _heal(source, _doubled(3)))["drift_event_id"]
    async with get_session_factory()() as db:
        history = await service.list_recoveries_for_event(event, _request(), limit=10, db=db)
    (own,) = history["recoveries"]
    assert own["id"] != first and own["status"] == "detected" and own["decided_by"] is None
    assert own["decision_note"] == f"The same repair already waits for a decision, as {first}."


async def test_ingest_files_no_second_copy_either():
    source = _source()
    ids = {(await _ingest(source, _doubled(seed)))["recovery_id"] for seed in (2, 3)}
    (item,) = await _waiting(source)
    assert ids == {item["id"]}


async def test_the_queue_worker_files_no_second_copy_either():
    source = f"kafka_{uuid.uuid4().hex[:8]}"
    code = _shim("schema", {"type": "schema_change", "added": ["n"], "removed": []})
    for i in range(2):
        rec_id = f"k{i}_{uuid.uuid4().hex[:8]}"
        await persist_recovery_row(
            BatchPayload(source_id=source, batch_id=rec_id),
            DriftDetectionResult(source_id=source, batch_id=rec_id, drift_detected=True, drift_type=DriftType.SCHEMA),
            RecoveryLoopResult(drift_event_id=rec_id + "_d", recovery_id=rec_id, status=RecoveryStatus.PENDING_APPROVAL,
                               shim=ShimResult(recovery_id=rec_id, shim_code=code)),
        )
    assert len(await _waiting(source)) == 1


async def test_an_approval_closes_every_other_repair_of_the_source():
    # Copies that an older version filed, and a repair worked out from data that the approved one changes.
    source = f"orders_{uuid.uuid4().hex[:8]}"
    other_source = await _file(f"other_{uuid.uuid4().hex[:8]}", "def transform(rows):\n    return rows\n")
    halve = _shim("statistical", {**KL, "max_kl": 2.0, "col_stats": {"v": {"baseline_mean": 10.0, "batch_mean": 20.0}}})
    filter_n = _shim("schema", {"type": "schema_change", "added": ["n"], "removed": []})
    chosen, copy_of_it, different = [await _file(source, code) for code in (halve, halve, filter_n)]

    await _approve(chosen)

    assert service._loop.get_deployed_shims(source) == [halve]
    assert await _waiting(source) == []
    for closed in (copy_of_it, different):
        rec = await _record(closed)
        assert (rec.status, rec.decided_by, rec.decision_note) == ("detected", None, f"Closed with the decision on {chosen}.")
        with pytest.raises(HTTPException) as exc:
            await _approve(closed)
        assert exc.value.status_code == 409
    assert (await _record(other_source)).status == "pending_approval"


async def test_a_rejection_closes_only_the_copies_of_the_same_repair():
    source = f"orders_{uuid.uuid4().hex[:8]}"
    old_code = "def transform(rows):\n    return rows[:1]\n"  # says nothing about what it does: compared as it is
    keep = await _file(source, _shim("schema", {"type": "schema_change", "added": ["n"], "removed": []}))
    refused, copy_of_it = [await _file(source, old_code) for _ in range(2)]

    await _reject(refused)

    assert [r["id"] for r in await _waiting(source)] == [keep]
    assert (await _record(refused)).status == "escalated" and (await _record(copy_of_it)).status == "detected"
    assert service._loop.get_deployed_shims(source) == []


async def test_a_repair_that_changes_nothing_cannot_be_approved_only_dismissed():
    source = _source()
    moved = [{**r, "amount": r["amount"] + 60} for r in _rows(300, 2)]
    held = (await _heal(source, moved))["recovery_id"]
    (item,) = await _waiting(source)
    assert item["changes_data"] is False and item["effect"] == NOTHING.format("the shift in column 'amount'")

    with pytest.raises(HTTPException) as exc:
        await _approve(held)
    assert exc.value.status_code == 409 and exc.value.detail == f"There is no repair to approve. {item['effect']}"
    assert [r["id"] for r in await _waiting(source)] == [held]  # the refusal decided nothing
    assert service._loop.get_deployed_shims(source) == []

    await _reject(held)
    assert await _waiting(source) == []


# ── BUG-657: an approved repair ends when the source is right again ────────

RENAMED_BACK = """def transform(rows):
    return [{("amount" if k == "amt" else k): v for k, v in r.items()} for r in rows]
"""


async def _approved_halving() -> tuple:
    source = _source()
    held = (await _heal(source, _doubled(2)))["recovery_id"]
    await _approve(held)
    return source, held


async def test_an_approved_repair_ends_with_the_first_batch_that_is_right_without_it():
    source, approved = await _approved_halving()
    right = _rows(300, 3)

    out = await _heal(source, right)

    assert out["healed"] and out["rows"] == right  # every amount used to come back halved
    assert [a["type"] for a in out["alerts"]] == ["repair_ended"] and out["shims_applied"] == 0
    assert service._loop.get_deployed_shims(source) == []
    rec = await _record(approved)
    assert (rec.status, rec.decided_by) == ("rolled_back", "ana") and "no longer needs it" in rec.error

    # The fault comes back: a person decides again.
    assert (await _heal(source, _doubled(4)))["healed"] is False
    assert len(await _waiting(source)) == 1


async def test_an_approved_repair_stays_while_the_source_needs_it():
    source, _ = await _approved_halving()
    # Doubled still, and a column is missing as well: wrong with the repair and without it.
    out = await _heal(source, [{k: v for k, v in r.items() if k != "region"} for r in _doubled(3)])
    assert out["healed"] is False and len(service._loop.get_deployed_shims(source)) == 1
    assert (await _heal(source, _doubled(4)))["healed"] is True


@pytest.mark.parametrize("send", [
    lambda source, rows: _ingest(source, rows),                          # returns no rows
    lambda source, rows: _heal(source, rows, mode="quarantine_only"),    # changes no row (BUG-633)
])
async def test_a_path_that_repairs_nothing_reports_the_fault_but_does_not_ask_again(send):
    source, _ = await _approved_halving()
    out = await send(source, _doubled(3))
    assert (out["drift_detected"], out["status"]) == (True, "detected")  # the caller's data is still doubled
    assert await _waiting(source) == []

    # Another fault, which the approved repair does not fix, does ask.
    await send(source, [{k: v for k, v in r.items() if k != "region"} for r in _doubled(4)])
    assert len(await _waiting(source)) == 1


async def test_a_batch_too_small_to_tell_keeps_the_version_nearer_to_the_baseline():
    source, _ = await _approved_halving()
    right, doubled = _rows(2, 5), _doubled(6)[:2]
    sent = await _heal(source, right)
    repaired = await _heal(source, copy.deepcopy(doubled))
    assert sent["rows"] == right and sent["shims_applied"] == 0
    assert [r["amount"] for r in repaired["rows"]] == [r["amount"] / 2 for r in doubled]
    assert len(service._loop.get_deployed_shims(source)) == 1  # two rows prove nothing: the repair stays


async def test_of_two_approved_repairs_only_the_one_that_is_not_needed_ends():
    source = _source()
    service._loop.deploy_approved_shim(source, RENAMED_BACK, "approved-before")
    await _approve((await _heal(source, _doubled(2)))["recovery_id"])

    def old_name(rows: list) -> list:
        return [{("amt" if k == "amount" else k): v for k, v in r.items()} for r in rows]

    both = await _heal(source, old_name(_doubled(3)))
    assert both["healed"] and both["shims_applied"] == 2
    for rows in (_rows(2, 9), _rows(300, 4)):  # the vendor repairs the amount, not the name
        out = await _heal(source, old_name(rows))
        assert out["healed"] and out["rows"] == rows and out["shims_applied"] == 1
    assert service._loop.get_deployed_shims(source) == [RENAMED_BACK]


async def test_the_kafka_worker_ends_an_approved_repair_too(tmp_path):
    source, approved = await _approved_halving()
    worker = MAPEKWorker(MAPEKConfig(
        source_id=source, duckdb_path=str(tmp_path / "lake.duckdb"), parquet_dir=str(tmp_path / "parquet")))
    worker._detector.register_baseline(source, _batch(source, _rows(600, 1)))
    worker._loop.hydrate_deployed_shims({source: service._loop.get_deployed_shims(source)})
    right = _rows(300, 3)
    todo, written, events = [_batch(source, copy.deepcopy(right))], [], []

    async def pull():
        await asyncio.sleep(0.01)
        return todo.pop() if todo else None

    async def persist(batch):
        written.append(batch.rows)

    async def emit(kind, *_):
        events.append(kind)

    worker._monitor_pull_batch, worker._execute_persist, worker._emit = pull, persist, emit
    worker._running = True
    task = asyncio.create_task(worker._run_forever())
    for _ in range(500):
        if written:
            break
        await asyncio.sleep(0.01)
    worker._running = False
    worker._stop_signal.set()
    await asyncio.wait_for(task, timeout=5)

    assert written == [right] and "repair_ended" in events
    assert worker._loop.get_deployed_shims(source) == [] and (await _record(approved)).status == "rolled_back"


async def test_copies_approved_before_this_rule_end_with_the_next_batch():
    source, _ = await _approved_halving()
    (code,) = service._loop.get_deployed_shims(source)
    service._loop.set_deployed_shims(source, [code] * 3)
    sent = _doubled(3)
    out = await _heal(source, sent)
    assert out["healed"] and [r["amount"] for r in out["rows"]] == [r["amount"] / 2 for r in sent]
    assert service._loop.get_deployed_shims(source) == [code]
