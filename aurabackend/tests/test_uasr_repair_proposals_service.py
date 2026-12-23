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
    async with get_session_factory()() as db:
        row = (await repair_proposals.approvals(db, source), await repair_proposals.get(db, results[0][0].id))[1]
    assert row.times_seen == 3


async def test_filing_never_touches_a_decision():
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    async with get_session_factory()() as db:
        await repair_proposals.record(db, source, [_repair()], rows_held=5, batch_id="b2", recovery_id="r2")
    row = await _row(pid)
    assert row.status == "approved" and row.decided_by == "ops@acme.test" and row.times_seen == 2


async def test_only_approved_repairs_are_authorizations():
    pid, source = await _file()
    async with get_session_factory()() as db:
        assert await repair_proposals.approvals(db, source) == {}
    await _decide("approve", pid, ACME)
    async with get_session_factory()() as db:
        auth = await repair_proposals.approvals(db, source)
    assert list(auth) == [("rescale", "amount", "100.0")]
    assert auth[("rescale", "amount", "100.0")]["proposal_id"] == pid
    assert auth[("rescale", "amount", "100.0")]["decided_by"] == "ops@acme.test"
    await _decide("revoke", pid, ACME)
    async with get_session_factory()() as db:
        assert await repair_proposals.approvals(db, source) == {}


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
    history = [r for r in await L.subject_history("acme", source.split("::", 1)[1]) if r.kind == repair_proposals.KIND_DECISION]
    assert len(history) == 1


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
    async with get_session_factory()() as db:
        assert list(await repair_proposals.approvals(db, source)) == [("rescale", "amount", "100.0")]

    await _lapse(pid)
    async with get_session_factory()() as db:
        assert await repair_proposals.approvals(db, source) == {}
    assert (await _row(pid)).status == "expired"
    with pytest.raises(HTTPException) as exc:  # a lapsed approval cannot be revoked: there is nothing to end
        await _decide("revoke", pid, ACME)
    assert exc.value.status_code == 409

    renewed = await _decide("approve", pid, ACME)
    assert renewed["proposal"]["status"] == "approved"
    async with get_session_factory()() as db:
        assert list(await repair_proposals.approvals(db, source)) == [("rescale", "amount", "100.0")]


async def test_a_batch_that_needs_a_lapsed_approval_puts_the_proposal_back_to_pending():
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    await _lapse(pid)
    async with get_session_factory()() as db:
        await repair_proposals.approvals(db, source)
    assert (await _row(pid)).status == "expired"  # no batch has needed it since, so nobody is asked anything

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
    own = source.split("::", 1)[1]
    [record] = [r for r in await L.subject_history("acme", own) if r.kind == repair_proposals.KIND_DECISION]
    assert record.payload["expires_at"] is not None


# ── the audit ledger ────────────────────────────────────────────────────────────────────

async def test_a_decision_is_chained_into_the_tenants_audit_ledger():
    pid, source = await _file()
    await _decide("approve", pid, ACME)
    own = source.split("::", 1)[1]
    [record] = [r for r in await L.subject_history("acme", own) if r.kind == repair_proposals.KIND_DECISION]
    assert record.preparer_id == "ops@acme.test" and record.subject_id == own
    assert record.payload["decision"] == "approved" and record.payload["proposal_id"] == pid
    assert record.payload["repair"] == {"type": "rescale", "column": "amount", "param": "100.0"}
    assert record.payload["note_sha256"].startswith("sha256:") and "note" not in record.payload  # a digest, never the text
    assert (await L.verify_chain("acme"))["ok"] is True


async def test_a_decision_the_ledger_cannot_record_is_not_made(monkeypatch):
    pid, _ = await _file()

    async def refuse(**kwargs):
        raise RuntimeError("the ledger is down")

    monkeypatch.setattr(L, "append_audit_with_retry", refuse)
    with pytest.raises(HTTPException) as exc:
        await _decide("approve", pid, ACME)
    assert exc.value.status_code == 503
    row = await _row(pid)
    assert row.status == "pending" and row.decided_by is None and row.decided_at is None

    monkeypatch.undo()  # the ledger is back: the same decision goes through
    assert (await _decide("approve", pid, ACME))["status"] == "approved"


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

    async def heal():
        async with get_session_factory()() as db:
            seen.append(await repair_proposals.approvals(db, source))

    await _during_the_ledger_write(monkeypatch, heal)
    out = await _decide("approve", pid, ACME)
    await heal()
    assert seen[0] == {} and list(seen[1]) == [("rescale", "amount", "100.0")]
    [record] = [r for r in await L.subject_history("acme", source.split("::", 1)[1]) if r.kind == repair_proposals.KIND_DECISION]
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
    await _decide("revoke", pid, ACME)
    history = [r.payload["decision"] for r in await L.subject_history("acme", source.split("::", 1)[1])
               if r.kind == repair_proposals.KIND_DECISION]
    assert sorted(history) == ["approved", "revoked"]


async def test_an_approval_that_never_reached_the_ledger_authorizes_nothing_and_goes_back_to_pending():
    # The process died between the claim and the ledger write.
    pid, source = await _file()
    async with get_session_factory()() as db:
        assert await repair_proposals.claim(
            db, pid, to="approved", allowed_from=("pending",), who="ops@acme.test", note=None,
            expires_at=datetime.now(timezone.utc) + timedelta(days=90))
        assert await repair_proposals.approvals(db, source) == {}
    await _raise_again(source)
    assert (await _row(pid)).status == "approved"  # it may still be on its way
    async with get_session_factory()() as db:
        await db.execute(update(RepairProposal).where(RepairProposal.id == pid).values(
            decided_at=datetime.now(timezone.utc) - 2 * repair_proposals.UNRECORDED_AFTER))
        await db.commit()
    await _raise_again(source)
    assert (await _row(pid)).status == "pending"
    assert (await _decide("approve", pid, ACME))["status"] == "approved"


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
