"""Proposals at the service boundary (ADR-002 phase 2c): who may decide, who is recorded, one winner, the ledger.

A real metadata database, a real detector and a real SQLite audit ledger; the endpoints are called as functions, the way
``test_uasr_approval_identity_and_race.py`` calls a recovery's."""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from starlette.requests import Request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import metadata_store.db as _metadata_db  # noqa: E402
from shared import audit_ledger as L  # noqa: E402
from uasr import repair_proposals, service  # noqa: E402
from uasr.db import get_session_factory, init_uasr_db  # noqa: E402
from uasr.models import ProvenRepair, RepairDecision, RepairProposal  # noqa: E402
from uasr.receipts import sha256_of  # noqa: E402

ACME = {"sub": "u-1", "email": "ops@acme.test", "org_id": "acme"}
COLLEAGUE = {"sub": "u-3", "email": "lead@acme.test", "org_id": "acme"}
OTHER = {"sub": "u-2", "email": "eve@other.test", "org_id": "other"}


@pytest.fixture(scope="module", autouse=True)
def _isolated_metadata_db():
    original = (_metadata_db.DATABASE_URL, _metadata_db._engine, _metadata_db._session_factory)
    path = os.path.join(tempfile.gettempdir(), f"aura_uasr_proposals_{uuid.uuid4().hex[:8]}.db")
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
        pass


@pytest_asyncio.fixture(autouse=True)
async def _tables_and_ledger(tmp_path, monkeypatch):
    await init_uasr_db()
    monkeypatch.setenv("AURA_LEDGER_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / ('l_' + uuid.uuid4().hex + '.db')}")
    L._engine = None
    L._session_factory = None
    L._schema_initialized = False
    L._tenant_locks.clear()
    await L.init_database()
    yield
    await L.close_database()


def _request(user: dict | None) -> Request:
    req = Request({"type": "http", "method": "POST", "headers": [], "query_string": b"", "path": "/x"})
    if user is not None:
        req.state.user = user
    return req


def _own(source: str) -> str:
    return source.split("::", 1)[-1]


async def _new_baseline(source: str, first: float = 10.25, **fields) -> dict:
    """Register 50 rows as the baseline of ``source``; another ``first`` amount makes it another baseline."""
    rows = [{"order_id": i, "amount": first + i, "fee": 1.5 + i} for i in range(50)]
    return await service.register_baseline(
        service.BaselineRequest(source_id=_own(source), rows=rows, **fields),
        _request(ACME if source.startswith("acme::") else None))


def _baseline_of(source: str, column: str = "amount") -> str | None:
    dist = service._detector.baseline_distributions(source).get(column)
    return dist.identity() if dist else None


def _repair(source: str, column: str = "amount", mean_z: float = 0.4) -> ProvenRepair:
    return ProvenRepair(type="rescale", column=column, proof={
        "rule": "unit_scale", "factor": 100.0, "rate_not_excluded": True, "mean_z": mean_z,
        "baseline": _baseline_of(source, column)})


async def _raise(source: str, *repairs: ProvenRepair, batch: str = "b2", rows_held: int = 10) -> list:
    """A batch of ``source`` that needs ``repairs`` (by default the one ``_file`` filed) and is held."""
    async with get_session_factory()() as db:
        return await repair_proposals.record(
            db, source, repairs or [_repair(source)], rows_held=rows_held, batch_id=batch, recovery_id="r")


async def _file(tenant: str | None = "acme", *, column: str = "amount") -> tuple[str, str]:
    """A pending proposal on a fresh source inside ``tenant``'s namespace (bare when None): (proposal id, source id)."""
    name = f"src_{uuid.uuid4().hex[:6]}"
    source = f"{tenant}::{name}" if tenant else name
    await _new_baseline(source)
    [row] = await _raise(source, _repair(source, column), batch="b1")
    return row.id, source


async def _decide(action: str, proposal_id: str, user: dict | None, who: str = "someone-else@victim.test", **approval):
    fn = {"approve": service.approve_proposal, "reject": service.reject_proposal, "revoke": service.revoke_proposal}[action]
    body = (service.ProposalApprovalRequest(approver=who, **approval) if action == "approve"
            else service.RejectionRequest(approver=who, reason="because"))
    async with get_session_factory()() as db:
        return await fn(proposal_id, body, _request(user), db=db)


async def _refused(action: str, proposal_id: str, user: dict | None, **approval) -> tuple[int, str]:
    with pytest.raises(HTTPException) as exc:
        await _decide(action, proposal_id, user, **approval)
    return exc.value.status_code, exc.value.detail


async def _stored(proposal_id: str) -> RepairProposal:
    async with get_session_factory()() as db:
        return await repair_proposals.get(db, proposal_id)


async def _detail(proposal_id: str, user: dict | None = ACME) -> dict:
    async with get_session_factory()() as db:
        return (await service.proposal_detail(proposal_id, _request(user), db=db))["proposal"]


async def _approvals(source: str) -> repair_proposals.Approvals:
    async with get_session_factory()() as db:
        return await repair_proposals.approvals(db, source)


async def _authorized(source: str) -> list:
    """The repairs the next batch of ``source`` may get: approved, and for the baseline it has."""
    return [sig for sig, a in (await _approvals(source)).in_force.items() if a["baseline"] == _baseline_of(source, sig[1])]


async def _list(user: dict | None, status: str = "all", source_id: str | None = None, limit: int = 200) -> list:
    async with get_session_factory()() as db:
        return (await service.list_proposals(
            _request(user), status=status, source_id=source_id, limit=limit, db=db))["proposals"]


async def _settle(source: str) -> None:
    async with get_session_factory()() as db:
        await repair_proposals.settle(db, RepairDecision.source_id == source)


async def _lapse(proposal_id: str) -> None:
    """Wait until a day after the approval ran out: everything about the proposal is that much older."""
    async with get_session_factory()() as db:
        p = await repair_proposals.get(db, proposal_id)
        waited = p.decisions[-1].expires_at - datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=1)
        p.first_seen_at, p.last_seen_at = p.first_seen_at - waited, p.last_seen_at - waited
        for d in p.decisions:
            d.decided_at, d.expires_at = d.decided_at - waited, d.expires_at and d.expires_at - waited
        await db.commit()


async def _decisions(source: str, tenant: str = "acme") -> list:
    """The decisions the audit ledger has for ``source``, in order."""
    return [r for r in await L.subject_history(tenant, _own(source)) if r.kind == repair_proposals.KIND_DECISION]


async def _chain(source: str) -> list:
    return [r.payload["decision"] for r in await _decisions(source)]


RESCALE = ("rescale", "amount", "100.0")


# ── filing ──────────────────────────────────────────────────────────────────────────────

async def test_a_repair_is_filed_once_and_each_later_batch_counts_it():
    pid, source = await _file()
    [again] = await _raise(source, rows_held=7)
    assert again.id == pid and again.times_seen == 2 and again.rows_held == 7
    assert (await _detail(pid))["last_batch_id"] == "b2"
    [other] = await _raise(source, _repair(source, "fee"))
    assert other.id != pid and other.times_seen == 1  # another column is another proposal


async def test_two_heals_filing_the_same_repair_at_once_leave_one_proposal():
    source = f"acme::src_{uuid.uuid4().hex[:6]}"
    results = await asyncio.gather(*(_raise(source, batch=b) for b in ("b1", "b2", "b3")))
    assert len({r[0].id for r in results}) == 1
    assert (await _stored(results[0][0].id)).times_seen == 3


async def test_a_batch_with_more_columns_than_one_batch_files_leaves_the_rest_to_the_next():
    source, columns = f"acme::src_{uuid.uuid4().hex[:6]}", [f"c{i:03}" for i in range(105)]
    repairs = [ProvenRepair(type="rescale", column=c, proof={"factor": 100.0}) for c in columns]
    first = await _raise(source, *repairs)
    assert [p.column_name for p in first] == columns[:100]
    second = await _raise(source, *repairs)
    assert [p.column_name for p in second[:5]] == columns[100:] and len(second) == 100
    assert len(await _list(ACME, source_id=_own(source))) == 105


@pytest.mark.parametrize("decision", ["approve", "reject", "revoke"])
async def test_a_batch_never_touches_a_decision_a_person_made(decision):
    pid, source = await _file()
    if decision == "revoke":
        await _decide("approve", pid, ACME)
    decided = (await _decide(decision, pid, ACME))["proposal"]
    [raised] = await _raise(source)
    for later in (await _detail(pid), repair_proposals.as_repair(raised)):
        assert later["status"] == decided["status"] and later["decided_by"] == "ops@acme.test" and later["times_seen"] == 2


async def test_only_approved_repairs_are_authorizations():
    pid, source = await _file()
    assert (await _approvals(source)).in_force == {}
    await _decide("approve", pid, ACME)
    auth = (await _approvals(source)).in_force
    assert list(auth) == [RESCALE]
    assert auth[RESCALE]["proposal_id"] == pid and auth[RESCALE]["decided_by"] == "ops@acme.test"
    assert auth[RESCALE]["baseline"] == _baseline_of(source)
    async with get_session_factory()() as heal:
        assert list((await repair_proposals.approvals(heal, source)).in_force) == [RESCALE]
        await _decide("revoke", pid, ACME)
        assert (await repair_proposals.approvals(heal, source)).in_force == {}  # read again, not remembered


async def test_a_repair_counts_as_declined_from_a_persons_no_until_somebody_approves_it(monkeypatch):
    pid, source = await _file()
    assert (await _approvals(source)).declined == frozenset()
    await _decide("reject", pid, ACME)
    assert (await _approvals(source)).declined == {RESCALE}
    _ledger_refuses(monkeypatch)
    assert (await _refused("approve", pid, ACME))[0] == 503
    assert (await _approvals(source)).declined == {RESCALE}  # the approval is not in force yet
    monkeypatch.undo()
    await _settle(source)
    assert (await _approvals(source)).declined == frozenset()
    await _decide("revoke", pid, ACME)
    assert (await _approvals(source)).declined == {RESCALE}


@pytest.mark.parametrize("state", ["no proposal", "pending", "approved", "lapsed"])
async def test_reading_the_approvals_leaves_the_database_writable(state):
    # Every drifted heal reads them, on a session it keeps open while it proves the repairs and the canary writes its
    # watches on another. A write left uncommitted here held SQLite's one write lock for the whole heal, so a rollback
    # could not be persisted and the heal answered 503 (BUG-347's class).
    source = f"acme::src_{uuid.uuid4().hex[:6]}"
    if state != "no proposal":
        pid, source = await _file()
        if state != "pending":
            await _decide("approve", pid, ACME)
        if state == "lapsed":
            await _lapse(pid)
    async with get_session_factory()() as heal:
        await repair_proposals.settle(heal, RepairDecision.source_id == source)
        await repair_proposals.approvals(heal, source)
        await asyncio.wait_for(_raise(f"acme::other_{uuid.uuid4().hex[:6]}"), 3)


# ── who may decide, and who is recorded ──────────────────────────────────────────────────

async def test_the_decision_is_recorded_under_the_authenticated_caller_not_the_body():
    pid, _ = await _file()
    out = await _decide("approve", pid, ACME, who="ceo@victim.test")
    assert out["proposal"]["decided_by"] == "ops@acme.test"
    out = await _decide("revoke", pid, {"sub": "u-9", "org_id": "acme"}, who="ceo@victim.test")
    assert out["proposal"]["decided_by"] == "u-9"  # no email: the subject


async def test_without_authentication_the_body_value_is_still_used():
    pid, _ = await _file(None)
    out = await _decide("approve", pid, None, who="local-dev")
    assert out["proposal"]["decided_by"] == "local-dev"


async def test_another_tenant_can_neither_see_nor_decide_on_a_proposal():
    pid, source = await _file("acme")
    for action in ("approve", "reject", "revoke"):
        assert (await _refused(action, pid, OTHER))[0] == 404
    with pytest.raises(HTTPException) as exc:
        await _detail(pid, OTHER)
    assert exc.value.status_code == 404
    assert pid not in [p["id"] for p in await _list(OTHER)] and pid in [p["id"] for p in await _list(ACME)]
    assert (await _stored(pid)).decisions == []


async def test_concurrent_approvals_have_one_winner_and_one_ledger_record():
    pid, source = await _file()
    results = await asyncio.gather(
        *[_decide("approve", pid, {"sub": f"u{i}", "org_id": "acme"}) for i in range(5)], return_exceptions=True)
    [won] = [r for r in results if isinstance(r, dict)]
    assert all(isinstance(r, HTTPException) and r.status_code in (409, 503) for r in results if r is not won), results
    [record] = await _decisions(source)
    assert record.preparer_id == won["proposal"]["decided_by"] and len((await _stored(pid)).decisions) == 1
    assert (await _detail(pid))["status"] == "approved"


async def test_of_two_people_deciding_at_once_one_is_told_that_the_other_was_first():
    pid, source = await _file()
    results = await asyncio.gather(
        _decide("approve", pid, ACME), _decide("reject", pid, COLLEAGUE), return_exceptions=True)
    made = await _stored(pid)
    assert [d.seq for d in made.decisions] == list(range(1, len(made.decisions) + 1))
    assert await _chain(source) == [d.decision for d in made.decisions]  # only decisions that were made, in their order
    for result, decision in zip(results, ("approved", "rejected")):
        if isinstance(result, HTTPException):
            assert result.status_code == 409, result.detail
        else:
            assert decision in [d.decision for d in made.decisions]
    assert any(isinstance(r, dict) for r in results)


async def test_unknown_id_is_404_and_only_the_states_that_allow_a_decision_accept_it():
    assert (await _refused("approve", "does-not-exist", ACME))[0] == 404
    pid, _ = await _file()
    assert (await _refused("revoke", pid, ACME))[0] == 409  # nothing approved yet
    await _decide("approve", pid, ACME)
    for action in ("approve", "reject"):
        code, detail = await _refused(action, pid, ACME)
        assert code == 409 and "is 'approved', so it cannot be" in detail
    await _decide("revoke", pid, ACME)
    assert (await _refused("revoke", pid, ACME))[0] == 409  # once is enough
    assert (await _decide("approve", pid, ACME))["status"] == "approved"  # a revoked one can be approved again
    assert (await _decide("revoke", pid, ACME))["status"] == "revoked"
    assert (await _refused("reject", pid, ACME))[0] == 409  # only what waits for an answer can be rejected
    rejected, _ = await _file()
    await _decide("reject", rejected, ACME)
    assert (await _refused("reject", rejected, COLLEAGUE))[0] == 409
    assert (await _decide("approve", rejected, ACME))["status"] == "approved"  # and so can a rejected one


async def test_a_decision_needs_a_name():
    pid, _ = await _file(None)
    for action in ("approve", "reject"):
        with pytest.raises(HTTPException) as exc:
            await _decide(action, pid, None, who="  ")
        assert exc.value.status_code == 422
    assert (await _stored(pid)).decisions == []


# ── an approval lapses ──────────────────────────────────────────────────────────────────

async def test_an_approval_has_an_expiry_and_a_lapsed_one_authorizes_nothing_until_it_is_renewed():
    pid, source = await _file()
    out = (await _decide("approve", pid, ACME))["proposal"]
    expires = datetime.fromisoformat(out["expires_at"])
    assert timedelta(days=89) < expires - datetime.now(timezone.utc).replace(tzinfo=None) < timedelta(days=91)  # a quarter by default
    assert await _authorized(source) == [RESCALE] and out["approval_ended"] is None

    await _lapse(pid)
    assert await _authorized(source) == []
    code, detail = await _refused("revoke", pid, ACME)  # a lapsed approval cannot be revoked: there is nothing to end
    assert code == 409 and "'expired'" in detail

    assert (await _decide("approve", pid, ACME))["proposal"]["status"] == "approved"
    assert await _authorized(source) == [RESCALE]


async def test_a_lapsed_approval_shows_as_lapsed_and_can_be_renewed_before_any_batch_needs_it():
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    await _lapse(pid)
    assert await _list(ACME, "approved", _own(source)) == []
    assert (await _refused("reject", pid, ACME))[0] == 409  # nobody is asked anything until a batch needs it
    [listed] = await _list(ACME, "expired", _own(source))
    assert (listed["id"], listed["approval_ended"]) == (pid, "lapsed")
    assert (await _decide("approve", pid, ACME))["status"] == "approved"
    await _lapse(pid)
    await _new_baseline(source, first=900.0)
    assert (await _detail(pid))["approval_ended"] == "lapsed"  # it was over before the baseline changed


async def test_a_repair_counts_as_lapsed_until_somebody_decides_on_it_again():
    pid, source = await _file()
    assert (await _approvals(source)).lapsed == frozenset()  # never approved
    await _decide("approve", pid, ACME)
    assert (await _approvals(source)).lapsed == frozenset()
    await _lapse(pid)
    assert (await _approvals(source)).lapsed == {RESCALE}
    await _raise(source)
    assert (await _detail(pid))["status"] == "pending" and (await _approvals(source)).lapsed == {RESCALE}
    await _decide("reject", pid, ACME)
    assert (await _approvals(source)).lapsed == frozenset()


async def test_a_batch_that_needs_a_lapsed_approval_puts_the_proposal_back_to_pending():
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    await _lapse(pid)
    assert (await _detail(pid))["status"] == "expired"  # no batch has needed it since, so nobody is asked anything

    [raised] = await _raise(source)
    answer, listed = repair_proposals.as_repair(raised), await _detail(pid)
    for entry in (answer, listed):
        assert entry["status"] == "pending" and entry["times_seen"] == 2
        # It still says whose approval it was, and why that is over.
        assert entry["decided_by"] == "ops@acme.test" and entry["approval_ended"] == "lapsed" and entry["expires_at"]
    assert (await _decide("reject", pid, ACME))["status"] == "rejected"  # and a person can now refuse it, not only renew it


async def test_the_expiry_is_bounded_and_only_an_approval_has_one():
    for days in (0, -1, 366):
        with pytest.raises(ValidationError):
            service.ProposalApprovalRequest(approver="x", expires_in_days=days)
    assert service.ProposalApprovalRequest(approver="x", expires_in_days=365).expires_in_days == 365
    pid, source = await _file()
    out = (await _decide("approve", pid, ACME, expires_in_days=30))["proposal"]
    assert datetime.fromisoformat(out["expires_at"]) - datetime.fromisoformat(out["decided_at"]) == timedelta(days=30)
    assert (await _decide("revoke", pid, ACME))["proposal"]["expires_at"] is None
    approved, revoked = await _decisions(source)
    assert approved.payload["expires_at"] and revoked.payload["expires_at"] is None


# ── an approval is given for one baseline ────────────────────────────────────────────────

async def test_a_new_baseline_ends_the_sources_approvals_and_says_how_many():
    pid, source = await _file()
    other, other_source = await _file()
    await _decide("approve", pid, ACME)
    await _decide("approve", other, ACME)

    assert (await _new_baseline(source, first=900.0))["approvals_ended"] == 1
    assert await _authorized(source) == [] and await _authorized(other_source) == [RESCALE]
    ended = await _detail(pid)
    # Its time is not over, so the date alone would say that it holds.
    assert (ended["status"], ended["approval_ended"], ended["decided_by"]) == ("expired", "new_baseline", "ops@acme.test")
    assert ended["expires_at"] > datetime.now(timezone.utc).isoformat()

    [raised] = await _raise(source)  # the next batch that needs the repair asks a person again
    assert repair_proposals.as_repair(raised)["status"] == (await _detail(pid))["status"] == "pending"
    assert (await _new_baseline(source, first=950.0))["approvals_ended"] == 0
    assert await _chain(source) == ["approved"]  # nobody decided anything


async def test_the_same_baseline_registered_again_ends_nothing():
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    assert (await _new_baseline(source))["approvals_ended"] == 0  # a job that loads the same history every night
    assert (await _new_baseline(source, first=900.0, only_if_absent=True))["status"] == "exists"  # what every pipeline run sends
    assert await _authorized(source) == [RESCALE] and (await _detail(pid))["status"] == "approved"


@pytest.mark.parametrize("revoked", [False, True])
async def test_the_old_baseline_registered_again_brings_an_approval_back_unless_somebody_revoked_it(revoked):
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    await _new_baseline(source, first=900.0)
    if revoked:
        assert (await _decide("revoke", pid, COLLEAGUE))["status"] == "revoked"
    await _new_baseline(source)
    assert await _authorized(source) == ([] if revoked else [RESCALE])
    assert (await _detail(pid))["status"] == ("revoked" if revoked else "approved")


async def test_a_proposal_measured_against_a_replaced_baseline_cannot_be_approved():
    # The person would vouch for a repair onto a baseline that is gone, and against the new one the same factor can
    # restore another currency.
    pid, source = await _file()
    await _new_baseline(source, first=900.0)
    code, detail = await _refused("approve", pid, ACME)
    assert code == 409 and "a baseline that has been replaced since" in detail
    await _raise(source)
    assert (await _decide("approve", pid, ACME))["status"] == "approved"


async def test_an_approval_made_while_the_baseline_is_replaced_does_not_hold_against_the_new_one(monkeypatch):
    # The two requests may run in any order, and in two instances of the service: each step of the one is tried between
    # the steps of the other.
    pid, source = await _file()
    await _during_the_ledger_write(monkeypatch, lambda: _new_baseline(source, first=900.0))
    out = await _decide("approve", pid, ACME)
    assert (out["status"], out["proposal"]["approval_ended"]) == ("expired", "new_baseline")
    assert await _authorized(source) == []
    monkeypatch.undo()

    pid, source = await _file()
    register = service._detector.register_baseline
    loop = asyncio.get_running_loop()

    def register_after_an_approval(*args):
        asyncio.run_coroutine_threadsafe(_decide("approve", pid, ACME), loop).result(10)
        return register(*args)

    monkeypatch.setattr(service._detector, "register_baseline", register_after_an_approval)
    await _new_baseline(source, first=900.0)
    assert (await _stored(pid)).decisions[-1].ledger_hash and await _authorized(source) == []


# ── the audit ledger ────────────────────────────────────────────────────────────────────

async def test_a_decision_is_chained_into_the_tenants_audit_ledger():
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    [record] = await _decisions(source)
    assert record.preparer_id == "ops@acme.test" and record.subject_id == _own(source)
    assert record.payload["decision"] == "approved" and record.payload["proposal_id"] == pid
    assert record.payload["seq"] == 1 and record.payload["repair"] == {"type": "rescale", "column": "amount", "param": "100.0"}
    assert record.payload["baseline"] == _baseline_of(source)
    assert record.payload["note_sha256"].startswith("sha256:") and "note" not in record.payload  # a digest, never the text
    assert (await L.verify_chain("acme"))["ok"] is True


async def test_the_note_is_kept_with_the_decision_and_the_ledger_has_its_digest():
    pid, source = await _file()
    assert (await _decide("reject", pid, ACME))["proposal"]["decision_note"] == "because"
    assert (await _detail(pid))["decision_note"] == "because"
    [record] = await _decisions(source)
    assert record.payload["note_sha256"] == sha256_of("because")


async def test_a_name_longer_than_the_ledgers_column_is_recorded_in_full_in_the_payload():
    pid, _ = await _file(None)
    name = "a" * 200
    await _decide("approve", pid, None, who=name)
    [record] = [r for r in await L.subject_history("unscoped", (await _stored(pid)).source_id)
                if r.kind == repair_proposals.KIND_DECISION]
    assert record.preparer_id == name[:128] and record.payload["decided_by"] == name


@pytest.mark.parametrize("source_id", ["", "  ", "acme::", "acme:: ", "::"])
def test_a_source_without_a_name_is_refused_because_the_ledger_cannot_file_anything_under_it(source_id):
    for request in (service.IngestRequest, service.BaselineRequest):
        with pytest.raises(ValidationError):
            request(source_id=source_id, rows=[{"a": 1}])


@pytest.mark.parametrize("source_id", ["orders", "acme::orders", "pipeline:p1:src a", "s3://bucket/x:", "Å"])
def test_any_other_source_name_is_accepted(source_id):
    for request in (service.IngestRequest, service.BaselineRequest):
        assert request(source_id=source_id, rows=[{"a": 1}]).source_id == source_id


def _ledger_refuses(monkeypatch) -> None:
    """Every write fails at once."""
    async def refuse(**kwargs):
        raise RuntimeError("the ledger is down")
    monkeypatch.setattr(L, "append_audit_with_retry", refuse)


def _ledger_hangs(monkeypatch) -> None:
    async def hang(**kwargs):
        await asyncio.sleep(60)
    monkeypatch.setattr(repair_proposals, "LEDGER_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(L, "append_audit_with_retry", hang)


def _ledger_answers_too_late(monkeypatch) -> None:
    """A write commits, and its answer comes when nobody waits for it any more."""
    append = L.append_audit_with_retry

    async def slow(**kwargs):
        await append(**kwargs)
        await asyncio.sleep(60)
    monkeypatch.setattr(repair_proposals, "LEDGER_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(L, "append_audit_with_retry", slow)


async def _during_the_ledger_write(monkeypatch, step) -> None:
    """Run ``step`` once, while the next decision is saved but not yet in the ledger."""
    append, pending = L.append_audit_with_retry, [step]

    async def wrapped(**kwargs):
        if pending:
            await pending.pop()()
        return await append(**kwargs)

    monkeypatch.setattr(L, "append_audit_with_retry", wrapped)


@pytest.mark.parametrize("trouble", [_ledger_refuses, _ledger_hangs, _ledger_answers_too_late])
async def test_an_approval_holds_once_the_ledger_has_it_and_not_before(monkeypatch, trouble):
    pid, source = await _file()
    await _decide("reject", pid, ACME)

    trouble(monkeypatch)
    for _ in range(2):  # trying again does not make a second approval of it
        code, detail = await _refused("approve", pid, ACME)
        until = (await _stored(pid)).decisions[-1].expires_at
        assert code == 503 and f"The approval by ops@acme.test until {until:%Y-%m-%d} is saved" in detail
        assert "not in force yet" in detail
    assert (await _approvals(source)).in_force == {}
    waiting = await _detail(pid)
    assert waiting["status"] == "rejected" and waiting["ledger_hash"] is None  # what held before still does
    assert [d.decision for d in (await _stored(pid)).decisions] == ["rejected", "approved"]

    monkeypatch.undo()  # the ledger is back, and nobody has to approve anything again
    [listed] = await _list(ACME, "approved", _own(source))
    assert listed["id"] == pid and await _authorized(source) == [RESCALE]
    records = await _decisions(source)
    assert [r.payload["decision"] for r in records] == ["rejected", "approved"]
    assert listed["ledger_hash"] == records[-1].record_hash


async def test_whoever_approved_and_tries_again_once_the_ledger_is_back_is_told_that_it_holds(monkeypatch):
    pid, source = await _file()
    _ledger_refuses(monkeypatch)
    assert (await _refused("approve", pid, ACME))[0] == 503
    monkeypatch.undo()
    assert (await _decide("approve", pid, ACME))["status"] == "approved"
    assert await _chain(source) == ["approved"]
    assert (await _refused("approve", pid, ACME))[0] == 409  # it is in force, and stays one approval


@pytest.mark.parametrize("who, approval", [
    (COLLEAGUE, {}), (ACME, {"expires_in_days": 365}), (ACME, {"note": "the vendor confirmed it"})],
    ids=["a colleague", "for longer", "with a note"])
async def test_whoever_asks_for_another_approval_is_not_told_that_theirs_holds(monkeypatch, who, approval):
    # What is saved is the first person's, with their name, their note and their 90 days.
    pid, source = await _file()
    _ledger_refuses(monkeypatch)
    assert (await _refused("approve", pid, ACME))[0] == 503
    code, detail = await _refused("approve", pid, who, **approval)
    assert code == 503 and "The approval by ops@acme.test until" in detail
    monkeypatch.undo()
    code, detail = await _refused("approve", pid, who, **approval)
    assert code == 409 and "is 'approved'" in detail
    assert await _chain(source) == ["approved"]


async def test_an_approval_for_the_new_baseline_is_taken_while_one_for_the_old_baseline_waits(monkeypatch):
    # The first one can never hold any more, so telling the second person that it takes effect by itself was wrong.
    pid, source = await _file()
    _ledger_refuses(monkeypatch)
    assert (await _refused("approve", pid, ACME))[0] == 503
    await _new_baseline(source, first=900.0)
    assert (await _detail(pid))["approval_ended"] is None  # nor did it end: it never held
    await _raise(source)
    code, detail = await _refused("approve", pid, COLLEAGUE)
    assert code == 503 and "The approval by lead@acme.test" in detail
    monkeypatch.undo()
    await _settle(source)
    assert await _authorized(source) == [RESCALE] and await _chain(source) == ["approved", "approved"]


async def test_an_approval_that_waited_past_a_new_baseline_is_not_taken_for_one_that_holds(monkeypatch):
    pid, source = await _file()
    _ledger_refuses(monkeypatch)
    assert (await _refused("approve", pid, ACME))[0] == 503
    await _new_baseline(source, first=900.0)
    monkeypatch.undo()
    code, detail = await _refused("approve", pid, ACME)
    assert code == 409 and "a baseline that has been replaced since" in detail


async def test_an_approval_that_waits_for_the_ledger_can_be_revoked_while_the_ledger_is_down(monkeypatch):
    # Otherwise it takes effect by itself later, and nobody could stop it.
    pid, source = await _file()
    _ledger_refuses(monkeypatch)
    assert (await _refused("approve", pid, ACME))[0] == 503
    assert (await _decide("revoke", pid, ACME))["status"] == "revoked"
    monkeypatch.undo()
    await _settle(source)
    assert await _authorized(source) == [] and await _chain(source) == ["approved", "revoked"]


@pytest.mark.parametrize("failures", [0, 1])
async def test_decisions_that_waited_are_chained_in_the_order_they_were_made(monkeypatch, failures):
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    _ledger_refuses(monkeypatch)
    await _decide("revoke", pid, ACME)
    assert (await _refused("approve", pid, ACME))[0] == 503
    monkeypatch.undo()
    append, failed = L.append_audit_with_retry, []

    async def fail_first(**kwargs):  # the approval must not get in before the revoke whose write failed
        if len(failed) < failures:
            failed.append(1)
            raise RuntimeError("one write failed")
        return await append(**kwargs)

    monkeypatch.setattr(L, "append_audit_with_retry", fail_first)
    await _settle(source)
    await _settle(source)
    assert await _chain(source) == ["approved", "revoked", "approved"]


async def test_whoever_looks_at_a_proposal_finishes_what_the_ledger_could_not_take(monkeypatch):
    pid, source = await _file()
    _ledger_refuses(monkeypatch)
    assert (await _refused("approve", pid, ACME))[0] == 503
    monkeypatch.undo()
    assert (await _detail(pid))["status"] == "approved"


@pytest.mark.parametrize("trouble", [_ledger_refuses, _ledger_hangs, _ledger_answers_too_late])
async def test_a_revoke_holds_without_the_ledger_and_is_chained_once_the_ledger_answers(monkeypatch, trouble):
    # It only stops a repair, so it must not wait for the audit trail; the trail gets it with the time it was made and
    # the evidence the person had, whatever batches came in between.
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    had = (await _stored(pid)).proof
    trouble(monkeypatch)
    out = await _decide("revoke", pid, ACME)
    assert out["status"] == "revoked" and out["proposal"]["ledger_hash"] is None
    assert (await _approvals(source)).in_force == {}

    await _raise(source, _repair(source, mean_z=2.7))
    assert (await _stored(pid)).proof != had
    monkeypatch.undo()
    await _settle(source)  # any batch, list or decision of the source does this
    records = await _decisions(source)
    assert [r.payload["decision"] for r in records] == ["approved", "revoked"]
    assert records[-1].decided_at == out["proposal"]["decided_at"] and records[-1].preparer_id == "ops@acme.test"
    assert records[-1].input_fingerprint == sha256_of(had)
    assert (await _detail(pid))["ledger_hash"] == records[-1].record_hash
    assert (await L.verify_chain("acme"))["ok"] is True


async def test_many_requests_finishing_the_same_decision_leave_one_record(monkeypatch):
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    _ledger_refuses(monkeypatch)
    await _decide("revoke", pid, ACME)
    monkeypatch.undo()
    await asyncio.gather(*(_list(ACME) for _ in range(6)))
    assert await _chain(source) == ["approved", "revoked"]


async def test_a_record_written_late_never_lands_after_a_newer_decision(monkeypatch):
    # One request starts to record a revoke and stalls. Another records it, and the proposal is approved again. The
    # stalled write then used to land, and the ledger's last word was 'revoked' while the approval held.
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    _ledger_refuses(monkeypatch)
    await _decide("revoke", pid, ACME)
    monkeypatch.undo()

    append, stalled, go_on = L.append_audit_with_retry, asyncio.Event(), asyncio.Event()

    async def stall_once(**kwargs):
        if not stalled.is_set():
            stalled.set()
            await go_on.wait()
        return await append(**kwargs)

    monkeypatch.setattr(L, "append_audit_with_retry", stall_once)
    slow = asyncio.create_task(_settle(source))
    await asyncio.wait_for(stalled.wait(), 5)
    await _decide("approve", pid, ACME)
    go_on.set()
    await slow
    assert await _chain(source) == ["approved", "revoked", "approved"]
    assert (await _detail(pid))["status"] == "approved"


async def test_a_batch_reads_what_people_decided_and_not_what_its_session_remembers():
    # A heal has loaded the proposal by the time it asks: it chains waiting decisions first, and that can take seconds.
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    async with get_session_factory()() as db:
        remembered = await repair_proposals.get(db, pid)
        assert [d.decision for d in remembered.decisions] == ["approved"]
        await _decide("revoke", pid, COLLEAGUE)
        read = await repair_proposals.approvals(db, source)
    assert read.in_force == {} and len(read.declined) == 1


async def test_an_approval_can_be_revoked_while_it_waits_for_the_ledger(monkeypatch):
    pid, source = await _file()
    await _during_the_ledger_write(monkeypatch, lambda: _decide("revoke", pid, COLLEAGUE))
    code, detail = await _refused("approve", pid, ACME)  # not told that it is approved
    assert code == 409 and "decided on again" in detail
    assert await _chain(source) == ["approved", "revoked"] and (await _approvals(source)).in_force == {}
    assert (await _detail(pid))["decided_by"] == "lead@acme.test"


async def test_a_batch_that_needs_a_repair_while_its_approval_is_renewed_changes_nothing_about_it(monkeypatch):
    # The person used to be told that the approval was not made, and a minute later it was in force.
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    await _lapse(pid)
    await _during_the_ledger_write(monkeypatch, lambda: _raise(source))
    assert (await _decide("approve", pid, ACME))["status"] == "approved"
    assert await _authorized(source) == [RESCALE] and await _chain(source) == ["approved", "approved"]


async def test_a_lapsed_approval_is_not_forgotten_while_its_renewal_waits_for_the_ledger(monkeypatch):
    # Forgotten, a batch that only the approval let through is held with nobody asked.
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    await _lapse(pid)
    _ledger_refuses(monkeypatch)
    assert (await _refused("approve", pid, ACME))[0] == 503
    assert (await _approvals(source)).lapsed == {RESCALE}
    monkeypatch.undo()
    await _settle(source)
    assert (await _approvals(source)).lapsed == frozenset() and await _authorized(source) == [RESCALE]


@pytest.mark.parametrize("action, status", [("approve", "approved"), ("revoke", "revoked")])
async def test_a_decision_whose_process_died_before_the_ledger_had_it_is_finished_by_the_next_request(
        monkeypatch, action, status):
    pid, source = await _file()
    if action == "revoke":
        await _decide("approve", pid, ACME)
    reached = asyncio.Event()

    async def never(**kwargs):
        reached.set()
        await asyncio.sleep(60)

    with monkeypatch.context() as patch:
        patch.setattr(L, "append_audit_with_retry", never)
        request = asyncio.create_task(_decide(action, pid, ACME))
        await asyncio.wait_for(reached.wait(), 5)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
    assert (await _approvals(source)).in_force == {}
    assert [p["id"] for p in await _list(ACME, status, _own(source))] == [pid]
    assert (await _chain(source))[-1] == status


async def test_a_decision_on_a_source_no_tenant_owns_is_not_in_the_admins_own_chain():
    # Its receipts are in the chain "unscoped" too, and in the admin's chain it read as a decision on their own source.
    admin = {**ACME, "role": "admin"}
    pid, source = await _file(None)
    assert [p["id"] for p in await _list(admin, "pending", source)] == [pid]  # and an admin can filter to it
    assert await _list(ACME, "pending", source) == []
    await _decide("approve", pid, admin)
    assert await _decisions(source) == [] and len(await _decisions(source, "unscoped")) == 1


# ── listing ─────────────────────────────────────────────────────────────────────────────

async def test_the_list_filters_by_status_and_source_and_refuses_an_unknown_status():
    pid, source = await _file()
    other, _ = await _file()
    await _decide("approve", other, ACME)
    assert [p["id"] for p in await _list(ACME, "pending", _own(source))] == [pid]
    approved = [p["id"] for p in await _list(ACME, "approved")]
    assert other in approved and pid not in approved
    with pytest.raises(HTTPException) as exc:
        await _list(ACME, "bogus")
    assert exc.value.status_code == 422


async def test_the_list_finds_a_status_past_its_first_page_and_stops_at_the_limit(monkeypatch):
    monkeypatch.setattr(service, "_LIST_PAGE", 2)
    user = {"sub": "u-7", "org_id": f"t{uuid.uuid4().hex[:6]}"}
    source = f"{user['org_id']}::feed"
    filed = [(await _raise(source, ProvenRepair(type="rescale", column=c, proof={"factor": 100.0})))[0].id for c in "abcdefg"]
    await _decide("reject", filed[0], user)
    assert [p["id"] for p in await _list(user, "rejected")] == [filed[0]]  # the oldest, so on the last page
    assert [p["id"] for p in await _list(user, "pending")] == filed[:0:-1]  # newest first, each once
    assert [p["id"] for p in await _list(user, "all", limit=3)] == filed[:3:-1]


async def test_a_proposal_a_batch_raises_while_the_list_is_read_is_not_left_out(monkeypatch):
    monkeypatch.setattr(service, "_LIST_PAGE", 2)
    user = {"sub": "u-7", "org_id": f"t{uuid.uuid4().hex[:6]}"}
    source = f"{user['org_id']}::feed"
    repairs = [ProvenRepair(type="rescale", column=c, proof={"factor": 100.0}) for c in "abcdefg"]
    filed = [(await _raise(source, repair))[0].id for repair in repairs]
    names, raised = service._baseline_names, []

    async def raise_the_oldest_after_the_first_page(*args):
        if not raised:
            raised.append(await _raise(source, repairs[0]))
        return await names(*args)

    monkeypatch.setattr(service, "_baseline_names", raise_the_oldest_after_the_first_page)
    assert [p["id"] for p in await _list(user, "pending")] == filed[::-1]


async def test_a_warned_proposal_says_so_wherever_it_is_shown():
    pid, source = await _file()
    assert "warning" not in await _detail(pid)
    [raised] = await _raise(source, _repair(source, mean_z=3.1))
    warning = repair_proposals.as_repair(raised)["warning"]
    assert "3.1 standard errors" in warning and "check the currency" in warning
    [listed] = await _list(ACME, "pending", _own(source))
    assert listed["warning"] == warning and listed["summary"].endswith(warning)


async def test_every_decision_is_kept():
    pid, _ = await _file()
    for action in ("reject", "approve", "revoke", "approve"):
        await _decide(action, pid, ACME)
    async with get_session_factory()() as db:
        rows = (await db.execute(select(RepairDecision).where(RepairDecision.proposal_id == pid)
                                 .order_by(RepairDecision.seq))).scalars().all()
    assert [(d.seq, d.decision) for d in rows] == [(1, "rejected"), (2, "approved"), (3, "revoked"), (4, "approved")]
    assert all(d.ledger_hash and d.decided_by == "ops@acme.test" for d in rows)
