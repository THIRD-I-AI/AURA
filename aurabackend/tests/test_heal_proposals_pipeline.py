"""ADR-002 phase 2c: a pipeline run says when a repair is waiting for a person to approve it.

A unit change that arrives in whole units (integer cents) restores exactly whatever the
factor behind it, and an exchange rate rounded to whole units looks the same, so UASR cannot
prove it. It holds the batch (every row comes back in ``quarantined_rows``) and files the
repair once per source as a proposal; each /uasr/heal answer lists the proposals it raised as
``proposed_repairs``. A run that ignored them would show only quarantined rows, and nobody
would learn that the fix is one approval away. What these tests pin:

* a batch run lists each proposal once per source, as UASR last described it (a person can
  decide on it while the run is still paging), and counts the distinct ones still pending;
* a stream counts the distinct pending proposals across micro-batches and names them when it
  degrades.

UASR is a stand-in over httpx.MockTransport, as at the end of tests/test_heal_phase2b_batch.py;
the real /uasr handlers are exercised there and in tests/test_heal_bug622_integer_cents.py.
No server is started and nothing leaves the process.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any, Callable, Dict, List, Optional, Set

import duckdb
import httpx
import pytest

from pipeline import engine as pipeline_engine
from pipeline import heal as heal_module
from pipeline.engine import PipelineEngine
from pipeline.models import Pipeline, PipelineSink, PipelineSource, PipelineStatus, SinkType, SourceType
from pipeline.streaming import path_confinement
from pipeline.streaming import streaming_engine as stream_engine
from pipeline.streaming.heal import MicroBatchHealer, _outcome
from pipeline.streaming.models import (
    StreamEvent,
    StreamPipeline,
    StreamPipelineStatus,
    StreamSink,
    StreamSinkType,
    StreamSource,
    StreamSourceType,
    WindowConfig,
    WindowType,
)
from pipeline.streaming.sinks.base import BaseSink
from pipeline.streaming.sources.base import BaseSource
from pipeline.streaming.streaming_engine import StreamingEngine

# The tests below replace httpx.AsyncClient (the heal modules reach it as ``httpx.AsyncClient``);
# the real class is kept to build the clients that talk to the stand-in.
_REAL_CLIENT = httpx.AsyncClient


# ── what UASR answers ──────────────────────────────────────────────────────────

def _proposal(proposal_id: str = "ab12cd34ef56ab12", status: str = "pending", times_seen: int = 1,
              column: str = "amount", factor: float = 100.0) -> Dict[str, Any]:
    """One entry of a heal answer's ``proposed_repairs``, shaped as uasr/repair_proposals.as_repair."""
    decided = status != "pending"
    return {
        "type": "rescale", "column": column, "proof": {"factor": factor, "rate_not_excluded": True},
        "proposal_id": proposal_id, "status": status, "times_seen": times_seen,
        "decided_by": "ops@acme.test" if decided else None,
        "decided_at": "2026-12-01T09:30:00+00:00" if decided else None,
    }


def _healed(rows: List[Dict[str, Any]], **extra: Any) -> Dict[str, Any]:
    """The answer for rows UASR passes: every row back, none held."""
    return {"healed": True, "degraded": False, "rows": rows, "quarantined_rows": [],
            "repairs": [], "alerts": [], **extra}


def _held(rows: List[Dict[str, Any]], **extra: Any) -> Dict[str, Any]:
    """The answer for rows whose only supported fix is a proposal: nothing is changed and every
    row comes back in ``quarantined_rows`` (uasr/recovery_loop.py, BUG-622)."""
    reason = ("column 'amount': the values are whole units, so that repair is proposed "
              "(see proposed_repairs) and not applied")
    return {"healed": False, "degraded": True, "rows": [], "repairs": [], "alerts": [],
            "quarantined_rows": [{"index": i, "row": r, "reason": reason} for i, r in enumerate(rows)],
            **extra}


def _applied(rows: List[Dict[str, Any]], proposal_id: str = "ab12cd34ef56ab12", **extra: Any) -> Dict[str, Any]:
    """The answer for a page UASR repaired under an approval: the proposal is no longer in ``proposed_repairs``; the
    repair is in ``repairs`` and its proof names the approval (uasr/recovery_loop.py, ADR-002 phase 2c)."""
    restored = [{**r, "amount": r["amount"] / 100} for r in rows]
    repair = {"type": "rescale", "column": "amount", "proof": {
        "factor": 100.0, "rate_not_excluded": True, "approved": True, "mean_z": 0.4,
        "approval": {"proposal_id": proposal_id, "decided_by": "ops@acme.test",
                     "decided_at": "2026-12-01T09:30:00", "expires_at": "2027-03-01T09:30:00"}}}
    return _healed(restored, repairs=[repair], **extra)


def _page(rows: List[Dict[str, Any]], proposal: Dict[str, Any]) -> Dict[str, Any]:
    """A page that raised ``proposal``: held while it is pending, passed once a person approved it."""
    return (_held if proposal["status"] == "pending" else _healed)(rows, proposed_repairs=[proposal])


# ── batch runs ─────────────────────────────────────────────────────────────────

class _Uasr:
    """UASR for batch runs. /uasr/baseline reports the baseline as registered (or registers it
    on first sight with ``has_baseline=False``); /uasr/heal answers each page with
    ``answer(source_id, page_index, rows)``, the index counting that source's pages."""

    def __init__(self, answer: Callable[[str, int, List[Dict[str, Any]]], Dict[str, Any]], *,
                 has_baseline: bool = True) -> None:
        self.answer = answer
        self.has_baseline = has_baseline
        self.registered: Set[str] = set()
        self.pages: Dict[str, List[List[Dict[str, Any]]]] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        source_id = body["source_id"]
        if request.url.path == "/uasr/baseline":
            known = self.has_baseline or source_id in self.registered
            self.registered.add(source_id)
            return httpx.Response(200, json={"status": "exists" if known else "registered"})
        pages = self.pages.setdefault(source_id, [])
        pages.append(body["rows"])
        return httpx.Response(200, json=self.answer(source_id, len(pages) - 1, body["rows"]))


def _reach(monkeypatch, uasr: _Uasr) -> None:
    monkeypatch.setattr(heal_module.httpx, "AsyncClient",
                        lambda **kw: _REAL_CLIENT(transport=httpx.MockTransport(uasr), **kw))


@pytest.fixture
def con():
    connection = duckdb.connect()
    yield connection
    connection.close()


def _table(con, name: str, rows: int) -> None:
    con.execute(f'CREATE TABLE "{name}" AS SELECT i AS id, i * 100 AS amount FROM range({rows}) r(i)')


async def _heal(monkeypatch, con, uasr: _Uasr, *tables: str, page_rows: int = 4) -> heal_module.RunHealer:
    monkeypatch.setattr(heal_module, "PAGE_MAX_ROWS", page_rows)
    _reach(monkeypatch, uasr)
    healer = heal_module.RunHealer(con, base_url="http://uasr", auth_headers=dict,
                                   pipeline_id="p", run_id="r")
    for name in tables or ("src",):
        await healer.heal_table(name, name)
    return healer


async def test_the_same_pending_proposal_on_every_page_is_one_entry_and_one_proposal(monkeypatch, con):
    _table(con, "src", 12)
    uasr = _Uasr(lambda _source, k, rows: _held(rows, proposed_repairs=[_proposal(times_seen=k + 1)]))
    healer = await _heal(monkeypatch, con, uasr)

    summary = healer.summary()
    source, = summary.sources
    assert len(uasr.pages[source.source_id]) == source.pages == 3
    assert source.proposed_repairs == [_proposal(times_seen=3)]  # one entry, as the last page put it
    assert summary.proposals == 1
    # Row handling is as it was: UASR's held rows are quarantined and none reached the table.
    assert (source.rows_in, source.rows_out, source.rows_quarantined) == (12, 0, 12)
    assert source.repairs == [] and summary.repairs == 0 and healer.degraded
    assert con.execute("SELECT count(*) FROM src").fetchone()[0] == 0


@pytest.mark.parametrize("first, second, pending", [("pending", "approved", 0), ("approved", "pending", 1)])
async def test_a_later_page_replaces_the_earlier_entry_of_the_same_proposal(monkeypatch, con, first, second, pending):
    # A person decides on a proposal while the run is paging: the run reports where it ended.
    _table(con, "src", 8)
    statuses = [first, second]
    uasr = _Uasr(lambda _source, k, rows: _page(rows, _proposal(status=statuses[k], times_seen=k + 1)))
    healer = await _heal(monkeypatch, con, uasr)

    summary = healer.summary()
    source, = summary.sources
    assert source.pages == 2
    assert source.proposed_repairs == [_proposal(status=second, times_seen=2)]
    assert summary.proposals == pending


async def test_a_proposal_a_later_page_ran_under_is_approved_in_the_summary_not_pending(monkeypatch, con):
    # Page 1 is held and raises the proposal, whose earlier approval lapsed; a person approves it; page 2 is repaired
    # under that approval, so it no longer lists the proposal, and the summary must not keep calling it pending, nor say
    # whose approval ended and what to check before approving.
    _table(con, "src", 8)
    asked = {**_proposal(), "approval_ended": "lapsed", "warning": "check the currency before you approve this",
             "decided_by": "before@acme.test", "decided_at": "2026-08-01T09:30:00", "expires_at": "2026-11-01T09:30:00"}
    uasr = _Uasr(lambda _source, k, rows: (
        _held(rows, proposed_repairs=[asked]) if k == 0 else _applied(rows)))
    healer = await _heal(monkeypatch, con, uasr)

    summary = healer.summary()
    source, = summary.sources
    assert source.proposed_repairs == [{
        **_proposal(), "status": "approved", "approval_ended": None,
        "decided_by": "ops@acme.test", "decided_at": "2026-12-01T09:30:00", "expires_at": "2027-03-01T09:30:00"}]
    assert summary.proposals == 0
    assert summary.repairs == 1 and (source.rows_in, source.rows_out, source.rows_quarantined) == (8, 4, 4)


async def test_an_approval_does_not_change_the_status_of_another_proposal(monkeypatch, con):
    _table(con, "src", 8)
    uasr = _Uasr(lambda _source, k, rows: (
        _held(rows, proposed_repairs=[_proposal("p1"), _proposal("p2", column="fee")]) if k == 0
        else _applied(rows, "p1", proposed_repairs=[_proposal("p2", column="fee")])))
    healer = await _heal(monkeypatch, con, uasr)

    source, = healer.summary().sources
    assert {p["proposal_id"]: p["status"] for p in source.proposed_repairs} == {"p1": "approved", "p2": "pending"}
    assert healer.summary().proposals == 1


async def test_entries_without_an_id_are_one_proposal_per_type_column_and_factor(monkeypatch, con):
    _table(con, "src", 12)

    def bare(column: str, factor: float) -> Dict[str, Any]:
        return {"type": "rescale", "column": column, "proof": {"factor": factor}, "status": "pending"}

    answers = [
        [bare("amount", 100.0)],
        [bare("amount", 100.0)],
        [bare("amount", 100.0), bare("amount", 10.0), bare("price", 100.0)],
    ]
    uasr = _Uasr(lambda _source, k, rows: _held(rows, proposed_repairs=answers[k]))
    healer = await _heal(monkeypatch, con, uasr)

    summary = healer.summary()
    source, = summary.sources
    assert [(p["column"], p["proof"]["factor"]) for p in source.proposed_repairs] == [
        ("amount", 100.0), ("amount", 10.0), ("price", 100.0)]
    assert summary.proposals == 3


async def test_a_source_keeps_fifty_proposals_and_the_kept_ones_stay_current(monkeypatch, con):
    _table(con, "src", 8)
    raised = [_proposal(f"id{i:02d}", column=f"c{i}") for i in range(60)]
    # Page 2: a kept proposal is approved (it must update), and one past the cap is too (it is not kept).
    later = [_proposal("id00", status="approved"), _proposal("id59", status="approved")]
    uasr = _Uasr(lambda _source, k, rows: _held(rows, proposed_repairs=raised if k == 0 else later))
    healer = await _heal(monkeypatch, con, uasr)

    summary = healer.summary()
    source, = summary.sources
    kept = {p["proposal_id"]: p["status"] for p in source.proposed_repairs}
    assert len(source.proposed_repairs) == len(kept) == 50
    assert kept["id00"] == "approved" and kept["id49"] == "pending" and "id50" not in kept and "id59" not in kept
    assert summary.proposals == 58  # all 60 that were raised, kept or not, less the two that were approved


async def test_proposals_are_counted_once_each_across_sources(monkeypatch, con):
    _table(con, "src", 4)
    _table(con, "other", 4)
    bare = {"type": "rescale", "column": "amount", "proof": {"factor": 100.0}, "status": "pending"}
    raised = {
        "pipeline:p:src": [_proposal("a1"), dict(bare)],
        "pipeline:p:other": [_proposal("b1"), _proposal("b2", status="approved"), dict(bare)],
    }
    uasr = _Uasr(lambda source_id, _k, rows: _held(rows, proposed_repairs=raised[source_id]))
    healer = await _heal(monkeypatch, con, uasr, "src", "other")

    summary = healer.summary()
    assert [len(s.proposed_repairs) for s in summary.sources] == [2, 3]
    # a1 and b1 wait on a person; the approved b2 needs no decision; an entry with no id is a
    # different proposal in each source, for nothing ties it to the other source's.
    assert summary.proposals == 4


@pytest.mark.parametrize("extra", [{}, {"proposed_repairs": None}, {"proposed_repairs": []}],
                         ids=["absent", "null", "empty"])
async def test_an_answer_without_proposals_leaves_the_summary_as_it_was(monkeypatch, con, extra):
    _table(con, "src", 8)
    uasr = _Uasr(lambda _source, _k, rows: _healed(rows, **extra))
    healer = await _heal(monkeypatch, con, uasr)

    summary = healer.summary()
    source, = summary.sources
    assert source.proposed_repairs == [] and summary.proposals == 0
    assert (source.mode, source.pages, source.rows_in, source.rows_out, source.rows_quarantined) == (
        "healed", 2, 8, 8, 0)
    assert not healer.degraded


@pytest.mark.parametrize("junk", ["pending", 7, {"proposal_id": "x", "status": "pending"}],
                         ids=["string", "number", "object"])
async def test_a_proposed_repairs_field_that_is_not_a_list_is_ignored(monkeypatch, con, junk):
    _table(con, "src", 8)
    uasr = _Uasr(lambda _source, _k, rows: _healed(rows, proposed_repairs=junk))
    healer = await _heal(monkeypatch, con, uasr)

    summary = healer.summary()
    source, = summary.sources
    assert source.mode == "healed" and source.proposed_repairs == [] and summary.proposals == 0


async def test_an_entry_that_is_not_a_proposal_is_skipped_and_never_fails_the_load(monkeypatch, con):
    # The field only reports a fix; the rows are accounted for separately, so a malformed entry
    # must not turn a load whose rows all checked out into a failed run.
    _table(con, "src", 8)
    uasr = _Uasr(lambda _source, _k, rows: _healed(rows, proposed_repairs=["amount", 7, None, ["rescale"], _proposal()]))
    healer = await _heal(monkeypatch, con, uasr)

    summary = healer.summary()
    source, = summary.sources
    assert source.mode == "healed" and source.rows_out == 8
    assert source.proposed_repairs == [_proposal()] and summary.proposals == 1


# A whole pipeline run: PipelineEngine builds the healer, writes the quarantine table and puts
# the healer's summary on the run record the API returns.

@pytest.fixture
def uploads(tmp_path, monkeypatch):
    """Where a pipeline run finds a tenant's uploaded source and writes its outputs."""
    monkeypatch.setenv("AURA_UPLOADS_ROOT", str(tmp_path / "uploads"))
    monkeypatch.delenv("AURA_STORAGE_BACKEND", raising=False)
    monkeypatch.setattr(pipeline_engine, "OUTPUT_DIR", str(tmp_path / "processed"))
    from shared.storage import reset_storage_backend

    reset_storage_backend()
    yield
    reset_storage_backend()


def _put_source(tmp_path, tenant: str, rows: int) -> None:
    """The tenant's uploaded src.duckdb, holding table ``t`` of ``rows`` rows."""
    from shared.storage import get_storage_backend

    path = tmp_path / f"build_{uuid.uuid4().hex[:8]}.duckdb"
    built = duckdb.connect(str(path))
    try:
        built.execute(f"CREATE TABLE t AS SELECT i AS id, i * 100 AS amount FROM range({rows}) r(i)")
    finally:
        built.close()
    get_storage_backend().write(tenant, "src.duckdb", path.read_bytes())


def _pipeline(pipeline_id: str) -> Pipeline:
    return Pipeline(
        id=pipeline_id, name="heal proposals",
        source=PipelineSource(type=SourceType.DUCKDB, connection={"database": "src.duckdb"}, table="t"),
        sink=PipelineSink(type=SinkType.DUCKDB, table="out"),
    )


async def test_a_run_reports_the_proposal_it_is_waiting_on(tmp_path, uploads, monkeypatch):
    monkeypatch.setattr(heal_module, "PAGE_MAX_ROWS", 10)
    uasr = _Uasr(lambda _source, k, rows: _held(rows, proposed_repairs=[_proposal(times_seen=k + 1)]),
                 has_baseline=False)
    _reach(monkeypatch, uasr)
    tenant, pid = "acme", f"pipe_{uuid.uuid4().hex[:8]}"
    _put_source(tmp_path, tenant, 40)

    first = await PipelineEngine().execute(_pipeline(pid), tenant=tenant)  # registers the baseline
    assert first.status == PipelineStatus.SUCCESS, first.error
    assert first.heal.proposals == 0 and first.heal.sources[0].proposed_repairs == []

    run = await PipelineEngine().execute(_pipeline(pid), tenant=tenant)
    assert run.status == PipelineStatus.DEGRADED, (run.error, run.heal)
    source, = run.heal.sources
    assert source.pages == 4 and source.proposed_repairs == [_proposal(times_seen=4)]
    assert run.heal.proposals == 1
    # The held rows are in the pipeline's quarantine table, as for any held row.
    assert run.heal.rows_quarantined == 40 and run.heal.quarantine_table == f"_aura_quarantine_{pid}"
    surfaced = run.model_dump()["heal"]  # what the run API returns
    assert surfaced["proposals"] == 1
    assert [p["proposal_id"] for p in surfaced["sources"][0]["proposed_repairs"]] == [_proposal()["proposal_id"]]


# ── streaming ──────────────────────────────────────────────────────────────────

def _events(n: int) -> List[StreamEvent]:
    return [StreamEvent(timestamp=1_000.0 + i, key="k", data={"id": i, "amount": 1999 + i}) for i in range(n)]


def test_the_outcome_carries_the_proposed_repairs_of_the_answer():
    events = _events(3)
    proposed = [_proposal("p1"), _proposal("p2", status="rejected")]
    outcome = _outcome(events, _held([e.data for e in events], proposed_repairs=proposed))

    assert outcome.proposed_repairs == proposed
    assert [ev.event_id for ev, _ in outcome.quarantined] == [e.event_id for e in events]
    assert outcome.repairs == []  # a proposal is not an applied repair


@pytest.mark.parametrize("extra", [{}, {"proposed_repairs": None}, {"proposed_repairs": []}],
                         ids=["absent", "null", "empty"])
def test_an_answer_without_proposals_gives_an_outcome_without_them(extra):
    events = _events(2)
    outcome = _outcome(events, _healed([e.data for e in events], **extra))
    assert outcome.proposed_repairs == []


async def test_the_healer_hands_the_proposals_of_the_answer_to_the_outcome():
    events = _events(3)
    proposed = [_proposal("p1")]
    pipeline = StreamPipeline(
        name="heal-proposals", source=StreamSource(type=StreamSourceType.SIMULATED, config={}),
        window=WindowConfig(type=WindowType.TUMBLING, size_seconds=5),
        sinks=[StreamSink(type=StreamSinkType.CONSOLE)], tenant_id="tenant_a")
    answer = _held([e.data for e in events], proposed_repairs=proposed)
    healer = MicroBatchHealer(pipeline, transport=httpx.MockTransport(lambda request: httpx.Response(200, json=answer)))
    healer.needs_baseline = False
    try:
        outcome = await healer.heal(events)
    finally:
        await healer.aclose()
    assert outcome.proposed_repairs == proposed


class _OneAtATime(BaseSource):
    """Hands out one event per read, then nothing: with batch_size 1 each event is a micro-batch."""

    def __init__(self, events: List[StreamEvent]) -> None:
        super().__init__({})
        self.events = list(events)

    async def start(self) -> None:
        self._running = True

    async def stop(self) -> None:
        self._running = False

    async def read_batch(self, max_events: int = 100) -> List[StreamEvent]:
        return [self.events.pop(0)] if self.events else []


class _NullSink(BaseSink):
    def __init__(self) -> None:
        super().__init__({})

    async def start(self) -> None:
        self._running = True

    async def stop(self) -> None:
        self._running = False

    async def emit_window(self, window, pipeline_id: str) -> None:
        return None


class _StreamUasr:
    """UASR for a stream whose source has a baseline: the n-th /uasr/heal call is answered by
    ``script[n](rows)``. ``gauge`` records the engine's heal_proposals as each call arrives,
    which is its value once the previous micro-batch was handled."""

    def __init__(self, script: List[Callable[[List[Dict[str, Any]]], Dict[str, Any]]]) -> None:
        self.script = script
        self.gauge: List[int] = []
        self.engine: Optional[StreamingEngine] = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/uasr/heal", request.url.path
        n = len(self.gauge)
        self.gauge.append(self.engine.metrics.heal_proposals)
        rows = json.loads(request.content)["rows"]
        return httpx.Response(200, json=self.script[n](rows) if n < len(self.script) else _healed(rows))


async def _until(cond: Callable[[], bool], timeout: float = 30.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond():
        if loop.time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


@pytest.fixture
async def stream(tmp_path, monkeypatch):
    """Starts a real StreamingEngine on ``events`` (one micro-batch each) healed by a ``_StreamUasr``;
    every engine it started is stopped afterwards."""
    monkeypatch.chdir(tmp_path)  # checkpoints
    monkeypatch.setattr(path_confinement, "STREAMING_OUTPUT_ROOT", str(tmp_path / "streaming_output"))
    started: List[StreamingEngine] = []

    async def start(uasr: _StreamUasr, events: List[StreamEvent]) -> StreamingEngine:
        pipeline = StreamPipeline(
            name="heal-proposals", source=StreamSource(type=StreamSourceType.SIMULATED, config={}),
            window=WindowConfig(type=WindowType.TUMBLING, size_seconds=5),
            sinks=[StreamSink(type=StreamSinkType.CONSOLE)],
            watermark_delay_seconds=0, checkpoint_interval_seconds=3600, tenant_id="tenant_a")
        source = _OneAtATime(events)

        def healer(p):
            h = MicroBatchHealer(p, transport=httpx.MockTransport(uasr))
            h.needs_baseline = False  # the source has a baseline: every micro-batch is healed
            return h

        monkeypatch.setattr(stream_engine, "_create_source", lambda _p: source)
        monkeypatch.setattr(stream_engine, "_create_sink", lambda _d, _p: _NullSink())
        monkeypatch.setattr(stream_engine, "_create_healer", healer)
        engine = StreamingEngine(pipeline, batch_size=1, tick_interval=0.01)
        uasr.engine = engine
        started.append(engine)
        await engine.start()
        return engine

    yield start
    while started:
        await started.pop().stop()


async def test_the_stream_counts_each_pending_proposal_once(stream):
    uasr = _StreamUasr([
        lambda rows: _healed(rows, proposed_repairs=[_proposal("p1"), _proposal("p2")]),
        lambda rows: _healed(rows, proposed_repairs=[_proposal("p1", times_seen=2)]),  # raised again
        lambda rows: _healed(rows, proposed_repairs=[_proposal("p2", status="approved")]),
        lambda rows: _healed(rows, proposed_repairs=[
            _proposal("p3"), _proposal("p4"), _proposal("p1", status="rejected")]),
    ])
    engine = await stream(uasr, _events(4))
    await _until(lambda: engine.metrics.events_in == 4)

    # Nothing before the first answer; two, and still two when p1 is raised again; one once p2
    # is approved; then p3 and p4 join and the rejected p1 leaves.
    assert uasr.gauge == [0, 2, 2, 1]
    assert engine.metrics.heal_proposals == 2


async def test_a_degraded_micro_batch_names_the_proposed_repairs_that_await_approval(stream):
    uasr = _StreamUasr([
        lambda rows: _held(rows, proposed_repairs=[_proposal("p1"), _proposal("p2")]),
        lambda rows: _held(rows, proposed_repairs=[
            _proposal("p1", status="approved"), _proposal("p2", status="rejected")]),
        lambda rows: _held(rows, alerts=[{"type": "null_rate"}], proposed_repairs=[_proposal("p3")]),
    ])
    engine = await stream(uasr, _events(3))
    await _until(lambda: engine.metrics.events_in == 3)

    assert [e for e in engine.metrics.errors if e.startswith("heal:")] == [
        "heal: 1 of 1 events quarantined; 2 proposed repair(s) await approval",
        "heal: 1 of 1 events quarantined",  # both were decided meanwhile: nothing awaits
        "heal: 1 of 1 events quarantined; alerts: null_rate; 1 proposed repair(s) await approval",
    ]
    assert engine.pipeline.status == StreamPipelineStatus.DEGRADED
    assert engine.metrics.heal_proposals == 1


async def test_a_micro_batch_held_for_another_reason_does_not_say_an_earlier_repair_awaits_approval(stream):
    # Somebody may have decided on p1 since: only an answer that raises it says where it stands.
    uasr = _StreamUasr([
        lambda rows: _held(rows, proposed_repairs=[_proposal("p1")]),
        lambda rows: _held(rows),
    ])
    engine = await stream(uasr, _events(2))
    await _until(lambda: engine.metrics.events_in == 2)

    assert [e for e in engine.metrics.errors if e.startswith("heal:")] == [
        "heal: 1 of 1 events quarantined; 1 proposed repair(s) await approval",
        "heal: 1 of 1 events quarantined",
    ]


async def test_a_proposal_the_stream_then_ran_under_is_no_longer_counted_as_awaiting_approval(stream):
    uasr = _StreamUasr([
        lambda rows: _held(rows, proposed_repairs=[_proposal("p1"), _proposal("p2", column="fee")]),
        lambda rows: _applied(rows, "p1", proposed_repairs=[_proposal("p2", column="fee")]),
        lambda rows: _healed(rows),
    ])
    engine = await stream(uasr, _events(3))
    await _until(lambda: engine.metrics.events_in == 3)

    assert uasr.gauge == [0, 2, 1]  # p1 left when a micro-batch ran under its approval; p2 still waits
    assert engine.metrics.heal_proposals == 1
