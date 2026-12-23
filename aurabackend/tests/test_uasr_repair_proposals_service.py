"""Proposals at the service boundary (ADR-002 phase 2c): who may decide, who is recorded, one winner, the ledger.

A real metadata database and a real SQLite audit ledger; the endpoints are called as functions, the way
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
from sqlalchemy import update
from starlette.requests import Request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import metadata_store.db as _metadata_db  # noqa: E402
from shared import audit_ledger as L  # noqa: E402
from uasr import repair_proposals, service  # noqa: E402
from uasr.db import get_session_factory, init_uasr_db  # noqa: E402
from uasr.models import ProvenRepair, RepairProposal  # noqa: E402

ACME = {"sub": "u-1", "email": "ops@acme.test", "org_id": "acme"}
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


def _repair(column: str = "amount", factor: float = 100.0) -> ProvenRepair:
    return ProvenRepair(type="rescale", column=column, proof={"rule": "unit_scale", "factor": factor, "whole_units": True})


async def _file(tenant: str | None = "acme", *, column: str = "amount") -> tuple[str, str]:
    """A pending proposal on a fresh source inside ``tenant``'s namespace (bare when None): (proposal id, source id)."""
    name = f"src_{uuid.uuid4().hex[:6]}"
    source = f"{tenant}::{name}" if tenant else name
    async with get_session_factory()() as db:
        [row] = await repair_proposals.record(
            db, source, [_repair(column)], rows_held=10, batch_id="b1", recovery_id="r1")
        return row.id, source


async def _raise_again(source: str) -> None:
    """The next batch of ``source`` that needs the same repair and is held."""
    async with get_session_factory()() as db:
        await repair_proposals.record(db, source, [_repair()], rows_held=10, batch_id="b2", recovery_id="r2")


async def _decide(action: str, proposal_id: str, user: dict | None, who: str = "someone-else@victim.test"):
    fn = {"approve": service.approve_proposal, "reject": service.reject_proposal, "revoke": service.revoke_proposal}[action]
    body = (service.ProposalApprovalRequest(approver=who) if action == "approve"
            else service.RejectionRequest(approver=who, reason="because"))
    async with get_session_factory()() as db:
        return await fn(proposal_id, body, _request(user), db=db)


async def _row(proposal_id: str) -> RepairProposal:
    async with get_session_factory()() as db:
        return await repair_proposals.get(db, proposal_id)


async def _in_force(source: str) -> dict:
    async with get_session_factory()() as db:
        return (await repair_proposals.approvals(db, source)).in_force


async def _list(user: dict | None, status: str = "all", source_id: str | None = None) -> list:
    async with get_session_factory()() as db:
        return (await service.list_proposals(
            _request(user), status=status, source_id=source_id, limit=200, db=db))["proposals"]


async def _wait_out_the_recording(proposal_id: str) -> None:
    """Age a decision past the time any request still works on it, and the approval's own expiry with it."""
    row = await _row(proposal_id)
    past = repair_proposals.UNRECORDED_AFTER + timedelta(seconds=5)
    async with get_session_factory()() as db:
        await db.execute(update(RepairProposal).where(RepairProposal.id == proposal_id).values(
            decided_at=row.decided_at - past))
        await db.commit()


async def _decisions(source: str, tenant: str = "acme") -> list:
    """The decisions the audit ledger has for ``source``, in order."""
    own = source.split("::", 1)[1] if "::" in source else source
    return [r for r in await L.subject_history(tenant, own) if r.kind == repair_proposals.KIND_DECISION]


RESCALE = ("rescale", "amount", "100.0")


# ── filing ──────────────────────────────────────────────────────────────────────────────

async def test_a_repair_is_filed_once_and_each_later_batch_counts_it():
    pid, source = await _file()
    async with get_session_factory()() as db:
        [again] = await repair_proposals.record(
            db, source, [_repair()], rows_held=7, batch_id="b2", recovery_id="r2")
    assert again.id == pid and again.times_seen == 2 and again.rows_held == 7 and again.last_batch_id == "b2"
    async with get_session_factory()() as db:
        [other] = await repair_proposals.record(
            db, source, [_repair("fee")], rows_held=7, batch_id="b2", recovery_id="r2")
    assert other.id != pid and other.times_seen == 1  # another column is another proposal


async def test_two_heals_filing_the_same_repair_at_once_leave_one_proposal():
    source = f"acme::src_{uuid.uuid4().hex[:6]}"

    async def one(batch: str):
        async with get_session_factory()() as db:
            return await repair_proposals.record(db, source, [_repair()], rows_held=3, batch_id=batch, recovery_id="r")

    results = await asyncio.gather(one("b1"), one("b2"), one("b3"))
    assert len({r[0].id for r in results}) == 1
    assert (await _row(results[0][0].id)).times_seen == 3


async def test_filing_never_touches_a_decision():
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    async with get_session_factory()() as db:
        await repair_proposals.record(db, source, [_repair()], rows_held=5, batch_id="b2", recovery_id="r2")
    row = await _row(pid)
    assert row.status == "approved" and row.decided_by == "ops@acme.test" and row.times_seen == 2


async def test_only_approved_repairs_are_authorizations():
    pid, source = await _file()
    assert await _in_force(source) == {}
    await _decide("approve", pid, ACME)
    auth = await _in_force(source)
    assert list(auth) == [RESCALE]
    assert auth[RESCALE]["proposal_id"] == pid and auth[RESCALE]["decided_by"] == "ops@acme.test"
    await _decide("revoke", pid, ACME)
    assert await _in_force(source) == {}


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
        await repair_proposals.approvals(heal, source)
        async with get_session_factory()() as canary:
            await asyncio.wait_for(repair_proposals.record(
                canary, f"acme::other_{uuid.uuid4().hex[:6]}", [_repair()], rows_held=1, batch_id="b", recovery_id="r"), 3)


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
        with pytest.raises(HTTPException) as exc:
            await _decide(action, pid, OTHER)
        assert exc.value.status_code == 404
    async with get_session_factory()() as db:
        with pytest.raises(HTTPException) as exc:
            await service.proposal_detail(pid, _request(OTHER), db=db)
        assert exc.value.status_code == 404
        listing = await service.list_proposals(_request(OTHER), status="all", source_id=None, limit=50, db=db)
        assert pid not in [p["id"] for p in listing["proposals"]]
        mine = await service.list_proposals(_request(ACME), status="all", source_id=None, limit=50, db=db)
        assert pid in [p["id"] for p in mine["proposals"]]
    row = await _row(pid)
    assert row.status == "pending" and row.decided_by is None


async def test_concurrent_approvals_have_one_winner_and_one_ledger_record():
    pid, source = await _file()
    results = await asyncio.gather(
        *[_decide("approve", pid, {"sub": f"u{i}", "org_id": "acme"}) for i in range(5)], return_exceptions=True)
    wins = [r for r in results if isinstance(r, dict)]
    conflicts = [r for r in results if isinstance(r, HTTPException) and r.status_code == 409]
    assert len(wins) == 1 and len(conflicts) == 4, results
    assert len(await _decisions(source)) == 1


async def test_unknown_id_is_404_and_only_the_states_that_allow_a_decision_accept_it():
    with pytest.raises(HTTPException) as exc:
        await _decide("approve", "does-not-exist", ACME)
    assert exc.value.status_code == 404
    pid, _ = await _file()
    with pytest.raises(HTTPException) as exc:  # nothing approved yet
        await _decide("revoke", pid, ACME)
    assert exc.value.status_code == 409
    await _decide("approve", pid, ACME)
    for action in ("approve", "reject"):
        with pytest.raises(HTTPException) as exc:
            await _decide(action, pid, ACME)
        assert exc.value.status_code == 409
    await _decide("revoke", pid, ACME)
    assert (await _decide("approve", pid, ACME))["status"] == "approved"  # a revoked one can be approved again
    rejected, _ = await _file()
    await _decide("reject", rejected, ACME)
    assert (await _decide("approve", rejected, ACME))["status"] == "approved"  # and so can a rejected one


# ── an approval lapses ──────────────────────────────────────────────────────────────────

async def _lapse(proposal_id: str, days: int = 1) -> None:
    async with get_session_factory()() as db:
        await db.execute(update(RepairProposal).where(RepairProposal.id == proposal_id).values(
            expires_at=datetime.now(timezone.utc) - timedelta(days=days)))
        await db.commit()


async def test_an_approval_has_an_expiry_and_a_lapsed_one_authorizes_nothing_until_it_is_renewed():
    pid, source = await _file()
    out = await _decide("approve", pid, ACME)
    expires = datetime.fromisoformat(out["proposal"]["expires_at"])
    assert timedelta(days=89) < expires - datetime.now(timezone.utc).replace(tzinfo=None) < timedelta(days=91)  # a quarter by default
    assert list(await _in_force(source)) == [RESCALE]

    await _lapse(pid)
    assert await _in_force(source) == {}
    with pytest.raises(HTTPException) as exc:  # a lapsed approval cannot be revoked: there is nothing to end
        await _decide("revoke", pid, ACME)
    assert exc.value.status_code == 409 and "'expired'" in exc.value.detail

    renewed = await _decide("approve", pid, ACME)
    assert renewed["proposal"]["status"] == "approved"
    assert list(await _in_force(source)) == [RESCALE]


async def test_a_lapsed_approval_shows_as_lapsed_and_can_be_renewed_before_any_batch_needs_it():
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    await _lapse(pid)
    own = source.split("::", 1)[1]
    assert await _list(ACME, "approved", own) == []
    [listed] = await _list(ACME, "expired", own)
    assert listed["id"] == pid
    assert (await _decide("approve", pid, ACME))["status"] == "approved"


async def test_a_repair_counts_as_lapsed_until_somebody_decides_on_it_again():
    async def lapsed():
        async with get_session_factory()() as db:
            return (await repair_proposals.approvals(db, source)).lapsed

    pid, source = await _file()
    assert await lapsed() == frozenset()  # never approved
    await _decide("approve", pid, ACME)
    assert await lapsed() == frozenset()
    await _lapse(pid)
    assert await lapsed() == {RESCALE}
    await _raise_again(source)
    assert (await _row(pid)).status == "pending" and await lapsed() == {RESCALE}
    await _decide("reject", pid, ACME)
    assert await lapsed() == frozenset()


async def test_a_batch_that_needs_a_lapsed_approval_puts_the_proposal_back_to_pending():
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    await _lapse(pid)
    async with get_session_factory()() as db:
        detail = await service.proposal_detail(pid, _request(ACME), db=db)
    assert detail["proposal"]["status"] == "expired"  # no batch has needed it since, so nobody is asked anything

    await _raise_again(source)
    row = await _row(pid)
    assert row.status == "pending" and row.times_seen == 2
    assert row.decided_by == "ops@acme.test" and row.expires_at is not None  # it still says whose approval lapsed, and when
    assert (await _decide("reject", pid, ACME))["status"] == "rejected"  # and a person can now refuse it, not only renew it


@pytest.mark.parametrize("decision", ["approve", "reject", "revoke"])
async def test_a_batch_never_touches_a_decision_a_person_made(decision):
    pid, source = await _file()
    if decision == "revoke":
        await _decide("approve", pid, ACME)
    decided = (await _decide(decision, pid, ACME))["proposal"]["status"]
    await _raise_again(source)
    assert (await _row(pid)).status == decided


async def test_the_expiry_is_bounded_and_a_rejection_or_a_revocation_clears_it():
    for days in (0, -1, 366):
        with pytest.raises(ValidationError):
            service.ProposalApprovalRequest(approver="x", expires_in_days=days)
    assert service.ProposalApprovalRequest(approver="x", expires_in_days=365).expires_in_days == 365
    pid, _ = await _file()
    await _decide("approve", pid, ACME)
    assert (await _decide("revoke", pid, ACME))["proposal"]["expires_at"] is None
    other, _ = await _file()
    assert (await _decide("reject", other, ACME))["proposal"]["expires_at"] is None


async def test_the_expiry_is_in_the_audit_ledger_record():
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    [record] = await _decisions(source)
    assert record.payload["expires_at"] is not None


# ── a new baseline ends the approvals ────────────────────────────────────────────────────

async def _new_baseline(source: str, **fields) -> dict:
    rows = [{"order_id": i, "amount": 10.25 + i} for i in range(50)]
    return await service.register_baseline(
        service.BaselineRequest(source_id=source.split("::", 1)[1], rows=rows, **fields), _request(ACME))


async def test_a_new_baseline_ends_the_sources_approvals_and_says_how_many():
    pid, source = await _file()
    other, other_source = await _file()
    rejected, _ = await _file()
    await _decide("approve", pid, ACME)
    await _decide("approve", other, ACME)
    await _decide("reject", rejected, ACME)

    assert (await _new_baseline(source))["approvals_ended"] == 1
    assert await _in_force(source) == {}
    row = await _row(pid)
    assert row.status == "expired" and row.expires_at <= datetime.now(timezone.utc).replace(tzinfo=None)
    assert row.decided_by == "ops@acme.test" and row.ledger_hash  # it still says whose approval it was
    assert list(await _in_force(other_source)) == [RESCALE] and (await _row(rejected)).status == "rejected"

    await _raise_again(source)  # the next batch that needs the repair asks a person again
    assert (await _row(pid)).status == "pending"
    assert (await _new_baseline(source))["approvals_ended"] == 0


async def test_a_baseline_that_is_kept_ends_nothing():
    pid, source = await _file()
    await _new_baseline(source)
    await _decide("approve", pid, ACME)
    out = await _new_baseline(source, only_if_absent=True)  # what every pipeline run sends
    assert out["status"] == "exists" and list(await _in_force(source)) == [RESCALE]


# ── the audit ledger ────────────────────────────────────────────────────────────────────

async def test_a_decision_is_chained_into_the_tenants_audit_ledger():
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    [record] = await _decisions(source)
    assert record.preparer_id == "ops@acme.test" and record.subject_id == source.split("::", 1)[1]
    assert record.payload["decision"] == "approved" and record.payload["proposal_id"] == pid
    assert record.payload["repair"] == {"type": "rescale", "column": "amount", "param": "100.0"}
    assert record.payload["note_sha256"].startswith("sha256:") and "note" not in record.payload  # a digest, never the text
    assert (await L.verify_chain("acme"))["ok"] is True


def _ledger_refuses(monkeypatch) -> None:
    """Every write fails at once; reads still work, so it is certain that nothing was recorded."""
    async def refuse(**kwargs):
        raise RuntimeError("the ledger is down")
    monkeypatch.setattr(L, "append_audit_with_retry", refuse)


def _ledger_hangs(monkeypatch) -> None:
    """Neither writes nor reads answer, so nobody can tell whether a decision was recorded."""
    async def hang(*args, **kwargs):
        await asyncio.sleep(60)
    monkeypatch.setattr(repair_proposals, "LEDGER_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(L, "append_audit_with_retry", hang)
    monkeypatch.setattr(L, "record_for_cert", hang)


def _ledger_answers_too_late(monkeypatch, *, commits: bool = True) -> list:
    """A write commits (or, with ``commits`` False, has not committed yet) when the caller stops waiting for it. Returns
    the writes that never reached the ledger."""
    append, lost = L.append_audit_with_retry, []

    async def slow(**kwargs):
        if commits:
            await append(**kwargs)
        else:
            lost.append(kwargs)
        await asyncio.sleep(60)
    monkeypatch.setattr(repair_proposals, "LEDGER_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(L, "append_audit_with_retry", slow)
    return lost


async def test_an_approval_the_ledger_cannot_record_is_not_made(monkeypatch):
    pid, source = await _file()
    await _decide("reject", pid, ACME)
    before = await _row(pid)

    _ledger_refuses(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        await _decide("approve", pid, {"sub": "u-9", "org_id": "acme"})
    assert exc.value.status_code == 503 and "was not made" in exc.value.detail
    after = await _row(pid)
    assert {c: getattr(after, c) for c in repair_proposals._DECISION} == {
        c: getattr(before, c) for c in repair_proposals._DECISION}  # the rejection it was, and whose

    monkeypatch.undo()  # the ledger is back: the same decision goes through
    assert (await _decide("approve", pid, ACME))["status"] == "approved"


async def test_an_approval_the_ledger_took_although_its_answer_came_too_late_is_made(monkeypatch):
    pid, source = await _file()
    _ledger_answers_too_late(monkeypatch)
    out = await _decide("approve", pid, ACME)
    assert out["status"] == "approved" and list(await _in_force(source)) == [RESCALE]
    [record] = await _decisions(source)
    assert out["proposal"]["ledger_hash"] == record.record_hash


async def test_a_revoke_the_ledger_took_although_its_answer_came_too_late_ends_the_approval(monkeypatch):
    # The ledger used to say 'revoked' while the approval was put back in force.
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    _ledger_answers_too_late(monkeypatch)
    out = await _decide("revoke", pid, ACME)
    assert out["status"] == "revoked" and await _in_force(source) == {}
    records = await _decisions(source)
    assert [r.payload["decision"] for r in records] == ["approved", "revoked"]
    assert out["proposal"]["ledger_hash"] == records[-1].record_hash


async def test_an_approval_the_ledger_may_still_take_counts_only_if_it_did(monkeypatch):
    for arrives in (True, False):
        pid, source = await _file()
        lost = _ledger_answers_too_late(monkeypatch, commits=False)
        with pytest.raises(HTTPException) as exc:
            await _decide("approve", pid, ACME)
        assert exc.value.status_code == 503 and "not in force" in exc.value.detail
        assert await _in_force(source) == {} and (await _row(pid)).status == "pending"
        monkeypatch.undo()
        with pytest.raises(HTTPException) as exc:  # nobody can decide over it while it may still arrive
            await _decide("reject", pid, ACME)
        assert exc.value.status_code == 409 and "still being recorded" in exc.value.detail

        if arrives:
            await L.append_audit_with_retry(**lost[0])
        else:
            await _wait_out_the_recording(pid)
        async with get_session_factory()() as db:  # the time runs out: what the ledger has decides
            monkeypatch.setattr(repair_proposals, "UNRECORDED_AFTER", timedelta(0))
            await repair_proposals.settle(db, RepairProposal.id == pid)
            monkeypatch.undo()
        row = await _row(pid)
        if arrives:
            assert row.status == "approved" and row.ledger_hash and list(await _in_force(source)) == [RESCALE]
        else:
            assert row.status == "pending" and await _in_force(source) == {}
            assert (row.decided_by, row.decided_at, row.expires_at) == (None, None, None)
            assert (await _decide("approve", pid, ACME))["status"] == "approved"


@pytest.mark.parametrize("broken", [_ledger_refuses, _ledger_hangs])
async def test_a_revoke_holds_without_the_ledger_and_is_chained_once_the_ledger_answers(monkeypatch, broken):
    # It only stops a repair, so it must not wait for the audit trail; the trail gets it with the time it was made.
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    broken(monkeypatch)
    out = await _decide("revoke", pid, ACME)
    assert out["status"] == "revoked" and out["proposal"]["ledger_hash"] is None
    assert await _in_force(source) == {}

    await _wait_out_the_recording(pid)
    made = (await _row(pid)).decided_at
    assert [p["ledger_hash"] for p in await _list(ACME, "revoked", source.split("::", 1)[1])] == [None]  # still down
    monkeypatch.undo()
    await _raise_again(source)  # any batch, list or decision that touches it finishes the record
    records = await _decisions(source)
    assert [r.payload["decision"] for r in records] == ["approved", "revoked"]
    assert records[-1].decided_at == made.isoformat() and records[-1].preparer_id == "ops@acme.test"
    row = await _row(pid)
    assert row.status == "revoked" and row.ledger_hash == records[-1].record_hash
    await _list(ACME)
    assert len(await _decisions(source)) == 2  # and only once
    assert (await L.verify_chain("acme"))["ok"] is True


async def _during_the_ledger_write(monkeypatch, step) -> None:
    """Run ``step`` once, while the next decision is claimed but not yet in the ledger."""
    append, pending = L.append_audit_with_retry, [step]

    async def wrapped(**kwargs):
        if pending:
            await pending.pop()()
        return await append(**kwargs)

    monkeypatch.setattr(L, "append_audit_with_retry", wrapped)


async def test_a_heal_sees_an_approval_only_once_the_ledger_has_it(monkeypatch):
    pid, source = await _file()
    seen = []

    async def look():
        seen.append((await _in_force(source), [p["status"] for p in await _list(ACME, source_id=source.split("::", 1)[1])]))

    await _during_the_ledger_write(monkeypatch, look)
    out = await _decide("approve", pid, ACME)
    await look()
    assert seen[0] == ({}, ["pending"]) and list(seen[1][0]) == [RESCALE] and seen[1][1] == ["approved"]
    [record] = await _decisions(source)
    assert out["proposal"]["ledger_hash"] == record.record_hash


async def test_a_second_decision_waits_until_the_first_is_recorded(monkeypatch):
    pid, source = await _file()
    refused = []

    async def revoke():
        with pytest.raises(HTTPException) as exc:
            await _decide("revoke", pid, ACME)
        refused.append((exc.value.status_code, exc.value.detail))

    await _during_the_ledger_write(monkeypatch, revoke)
    await _decide("approve", pid, ACME)
    [(code, detail)] = refused
    assert code == 409 and "still being recorded" in detail
    assert (await _row(pid)).status == "approved"
    refused.clear()
    await _during_the_ledger_write(monkeypatch, revoke)  # a second revoke is not told that the first one is final
    await _decide("revoke", pid, ACME)
    [(code, detail)] = refused
    assert code == 409 and "still being recorded" in detail
    assert [r.payload["decision"] for r in await _decisions(source)] == ["approved", "revoked"]


async def _die_during_the_ledger_write(monkeypatch, action: str, proposal_id: str) -> None:
    """Make a decision in a process that stops after the claim and before the ledger has it."""
    reached = asyncio.Event()

    async def never(**kwargs):
        reached.set()
        await asyncio.sleep(60)
    with monkeypatch.context() as patch:
        patch.setattr(L, "append_audit_with_retry", never)
        request = asyncio.create_task(_decide(action, proposal_id, ACME))
        await asyncio.wait_for(reached.wait(), 5)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request


async def test_an_approval_whose_process_died_authorizes_nothing_and_can_be_made_again(monkeypatch):
    pid, source = await _file()
    await _die_during_the_ledger_write(monkeypatch, "approve", pid)
    assert await _in_force(source) == {}
    await _raise_again(source)
    assert (await _row(pid)).status == "pending" and (await _row(pid)).decided_by  # it may still be on its way
    await _wait_out_the_recording(pid)
    [listed] = await _list(ACME, "pending", source.split("::", 1)[1])  # no batch has to come first
    assert (listed["decided_by"], listed["decided_at"], listed["expires_at"]) == (None, None, None)
    assert (await _decide("approve", pid, ACME))["status"] == "approved"
    assert len(await _decisions(source)) == 1


async def test_a_revoke_whose_process_died_holds_and_reaches_the_ledger(monkeypatch):
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    await _die_during_the_ledger_write(monkeypatch, "revoke", pid)
    assert await _in_force(source) == {}
    await _wait_out_the_recording(pid)
    assert (await _decide("approve", pid, ACME))["status"] == "approved"  # the revoke is chained first, then this
    assert [r.payload["decision"] for r in await _decisions(source)] == ["approved", "revoked", "approved"]


async def test_a_request_that_stalled_past_the_limit_is_not_told_its_approval_is_in_force(monkeypatch):
    pid, source = await _file()

    async def a_batch_much_later():
        await _wait_out_the_recording(pid)
        await _raise_again(source)

    await _during_the_ledger_write(monkeypatch, a_batch_much_later)
    with pytest.raises(HTTPException) as exc:
        await _decide("approve", pid, ACME)
    assert exc.value.status_code == 409 and "changed while" in exc.value.detail
    assert (await _row(pid)).status == "pending" and await _in_force(source) == {}


async def test_an_approval_being_recorded_while_the_baseline_changes_is_not_in_force(monkeypatch):
    pid, source = await _file()
    await _during_the_ledger_write(monkeypatch, lambda: _new_baseline(source))
    with pytest.raises(HTTPException) as exc:
        await _decide("approve", pid, ACME)
    assert exc.value.status_code == 409 and "changed while" in exc.value.detail
    assert await _in_force(source) == {}


async def test_a_decision_on_a_source_no_tenant_owns_is_not_in_the_admins_own_chain():
    # Its receipts are in the chain "unscoped" too, and in the admin's chain it read as a decision on their own source.
    admin = {**ACME, "role": "admin"}
    pid, source = await _file(None)
    assert [p["id"] for p in await _list(admin, "pending", source)] == [pid]  # and an admin can filter to it
    assert await _list(ACME, "pending", source) == []
    await _decide("approve", pid, admin)
    assert await _decisions(source) == [] and len(await _decisions(source, "unscoped")) == 1


async def test_a_decision_needs_a_name():
    pid, _ = await _file(None)
    for action in ("approve", "reject"):
        with pytest.raises(HTTPException) as exc:
            await _decide(action, pid, None, who="  ")
        assert exc.value.status_code == 422
    assert (await _row(pid)).status == "pending"


# ── listing ─────────────────────────────────────────────────────────────────────────────

async def test_the_list_filters_by_status_and_source_and_refuses_an_unknown_status():
    pid, source = await _file()
    other, _ = await _file()
    await _decide("approve", other, ACME)
    own = source.split("::", 1)[1]
    async with get_session_factory()() as db:
        pending = await service.list_proposals(_request(ACME), status="pending", source_id=own, limit=50, db=db)
        assert [p["id"] for p in pending["proposals"]] == [pid]
        approved = await service.list_proposals(_request(ACME), status="approved", source_id=None, limit=50, db=db)
        assert other in [p["id"] for p in approved["proposals"]] and pid not in [p["id"] for p in approved["proposals"]]
        with pytest.raises(HTTPException) as exc:
            await service.list_proposals(_request(ACME), status="bogus", source_id=None, limit=50, db=db)
        assert exc.value.status_code == 422
