"""Proposals: repairs a batch supports but cannot prove, waiting for a person (ADR-002, phase 2c).

A unit change that arrives in whole units (integer cents) restores exactly whatever the factor behind it, and an
exchange rate rounded to whole units looks the same, so no batch can prove it (``actuator_agent._in_whole_units``).
``RecoveryLoop.prove_repairs`` holds such a batch and names the repair. This module keeps what it named, once per
source and repair rather than once per batch, so that a person can decide on it and the decision outlives the batch
that raised it.

Approving a proposal authorizes exactly one repair for exactly one source, measured against the baseline the source has
now. It applies nothing by itself and is not a standing transform: every heal still proves the repair on its own batch
(``prove_repairs`` re-runs the scale proof, waiving only the whole-unit mean test, because the person has answered the
question that test asks), the canary watches it, and revoking it ends it.

A decision is written to the proposal first and chained into the audit ledger second, and the two can part: the process
dies in between, or the ledger commits after the request stopped waiting for it. So a proposal is ``approved`` only once
the ledger has the approval; a rejection or a revoke, which only stops a repair, holds from the moment it is made; and
``settle`` finishes whatever was left without its record.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, NamedTuple, Optional, Sequence

from sqlalchemy import and_, case, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from shared import audit_ledger
from shared.logging_config import get_logger

from .actuator_agent import _WHOLE_UNITS_MEAN_Z
from .models import ProvenRepair, RepairProposal
from .receipts import LEDGER_TIMEOUT_SECONDS, sha256_of
from .repair_canary import Signature, repair_signature
from .tenancy import SEPARATOR, source_tenant

logger = get_logger("uasr.repair_proposals")

PENDING, APPROVED, REJECTED, REVOKED, EXPIRED = "pending", "approved", "rejected", "revoked", "expired"
STATUSES = (PENDING, APPROVED, REJECTED, REVOKED, EXPIRED)

# An approval vouches that the feed is in this unit AND this currency, and nothing in a batch can tell a rate near 1 from
# the unit change, so it lapses: a person confirms again, or the repair goes back to being proposed. The default is a
# quarter; the longest a person may grant is a year.
DEFAULT_EXPIRY_DAYS = 90
MAX_EXPIRY_DAYS = 365

# What a person may do to a proposal in each status. A rejected, revoked or expired proposal can be approved (the person
# changed their mind, the feed did, or the approval lapsed). An approval in force is ended with a revoke, not approved a
# second time: while the second one waited for its ledger record the first would not count either.
APPROVE_FROM = (PENDING, REJECTED, REVOKED, EXPIRED)
REJECT_FROM = (PENDING,)
REVOKE_FROM = (APPROVED,)

# The audit ledger kind of a person's decision on a proposal; the heal receipts are ``uasr.heal``.
KIND_DECISION = "uasr.repair_decision"

# A decision without its ledger record for this long has no request working on it any more: the waits of one (the
# database lock, the ledger write, the look-up after a failed write) are bounded and add up to half of this.
UNRECORDED_AFTER = timedelta(minutes=1)

# A batch that changes the unit of hundreds of columns files at most this many proposals; the rest are held all
# the same, with the reason, and are filed by the next batch.
MAX_PER_BATCH = 100

# What a decision writes, which is what one that was not made puts back.
_DECISION = ("status", "decided_by", "decision_note", "decided_at", "expires_at", "ledger_hash")
_UNDECIDED = {**dict.fromkeys(_DECISION), "status": PENDING}
_BEING_RECORDED = "has a decision that is still being recorded; try again in a minute"


class DecisionRefused(Exception):
    """The proposal does not take this decision now. The text completes "Proposal 'x' ..."."""


class DecisionNotRecorded(Exception):
    """The audit ledger does not have the approval, so it is not in force."""


class Approvals(NamedTuple):
    """What people have decided about one source's repairs, as its next batch needs to know it."""
    in_force: Dict[Signature, Dict[str, Any]]  # who approved the repair, when, and until when
    lapsed: FrozenSet[Signature]  # approved once, and nobody has decided on it since the approval ended


def _now() -> datetime:
    """UTC without a timezone, as the columns read back (NaiveUTCDateTime): SQLAlchemy also compares them in Python."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _warning(proof: Mapping[str, Any]) -> Optional[str]:
    """What to check before approving a repair whose batch the mean test refuses. Only a lapsed approval brings such a
    batch here, and the feed may have changed currency since it was given."""
    mean_z = float(proof.get("mean_z") or 0)
    if mean_z <= _WHOLE_UNITS_MEAN_Z:
        return None
    return (f"The last batch's mean is {mean_z:.1f} standard errors from the baseline's, as after a currency conversion: "
            "check the currency before you approve this.")


def summary_of(column: str, proof: Mapping[str, Any]) -> str:
    text = f"column '{column}' changed units by a factor of {float(proof.get('factor') or 0):g}: restoring it is proposed"
    warning = _warning(proof)
    return f"{text}. {warning}" if warning else text


def serialize(p: RepairProposal) -> Dict[str, Any]:
    proof = p.proof or {}
    return {
        "id": p.id,
        "source_id": p.source_id,
        "repair": {"type": p.repair_type, "column": p.column_name, "factor": proof.get("factor")},
        "status": p.status,
        "summary": summary_of(p.column_name, proof),
        "times_seen": p.times_seen,
        "rows_held": p.rows_held,
        "proof": proof,
        "first_seen_at": _iso(p.first_seen_at),
        "last_seen_at": _iso(p.last_seen_at),
        "last_batch_id": p.last_batch_id,
        "last_recovery_id": p.last_recovery_id,
        "decided_by": p.decided_by,
        "decision_note": p.decision_note,
        "decided_at": _iso(p.decided_at),
        "expires_at": _iso(p.expires_at),
        "ledger_hash": p.ledger_hash,
    }


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def as_repair(p: RepairProposal) -> Dict[str, Any]:
    """The proposal as an entry of a heal response's ``proposed_repairs``: the repair, and what to do about it."""
    warning = _warning(p.proof or {})
    return {
        "type": p.repair_type, "column": p.column_name, "proof": p.proof or {},
        "proposal_id": p.id, "status": p.status, "times_seen": p.times_seen,
        "decided_by": p.decided_by, "decided_at": _iso(p.decided_at), "expires_at": _iso(p.expires_at),
        **({"warning": warning} if warning else {}),
    }


async def _find(db: AsyncSession, source_id: str, repair_type: str, column: str, param: str) -> Optional[RepairProposal]:
    return (await db.execute(select(RepairProposal).where(
        RepairProposal.source_id == source_id, RepairProposal.repair_type == repair_type,
        RepairProposal.column_name == column, RepairProposal.param == param))).scalar_one_or_none()


async def get(db: AsyncSession, proposal_id: str) -> Optional[RepairProposal]:
    return (await db.execute(select(RepairProposal).where(RepairProposal.id == proposal_id))).scalar_one_or_none()


# ── what a batch does to them ────────────────────────────────────────────────────────────

async def record(db: AsyncSession, source_id: str, proposals: Sequence[ProvenRepair], *, rows_held: int,
                 batch_id: str, recovery_id: str) -> List[RepairProposal]:
    """File the repairs a batch proposed: a new proposal for each repair this source has not met, and for one it
    has, a count of the batch and the batch's proof. A person's decision is never touched here, but an approval that
    lapsed is no longer one: the batch that needs it puts the proposal back to pending, which is what a run counts and
    the list shows, and the proposal still says whose approval it was and when it ended."""
    await settle(db, RepairProposal.source_id == source_id)
    out: List[RepairProposal] = []
    now = _now()
    for repair in list(proposals)[:MAX_PER_BATCH]:
        sig = repair_signature(repair.type, repair.column, repair.proof)
        if sig is None:
            continue
        _, column, param = sig
        row = await _find(db, source_id, repair.type, column, param)
        if row is None:
            row = RepairProposal(
                id=uuid.uuid4().hex[:16], source_id=source_id, repair_type=repair.type, column_name=column,
                param=param, proof=dict(repair.proof), status=PENDING, times_seen=1, rows_held=rows_held,
                last_batch_id=batch_id, last_recovery_id=recovery_id, first_seen_at=now, last_seen_at=now)
            db.add(row)
            try:
                await db.commit()
            except IntegrityError:  # another process filed the same repair between the read and the write
                await db.rollback()
                row = await _find(db, source_id, repair.type, column, param)
                if row is None:
                    raise
            else:
                out.append(row)
                continue
        # Counted in SQL, not read and written back: two heals of one source are serialised by the canary lock, but
        # a count that two processes could lose is not a count.
        await db.execute(update(RepairProposal).where(RepairProposal.id == row.id).values(
            status=case((RepairProposal.status == EXPIRED, PENDING), else_=RepairProposal.status),
            times_seen=RepairProposal.times_seen + 1, rows_held=rows_held, proof=dict(repair.proof),
            last_batch_id=batch_id, last_recovery_id=recovery_id, last_seen_at=now))
        await db.commit()
        await db.refresh(row)
        out.append(row)
    return out


async def approvals(db: AsyncSession, source_id: str) -> Approvals:
    """The repairs people approved for ``source_id``, in force or lapsed.

    Reads only. Every drifted heal calls this on a session it keeps open while it proves the repairs, and a write here,
    even one that matches no row, would hold SQLite's write lock through the heal and keep the canary from persisting a
    rollback (BUG-347's class). ``settle`` is what marks a lapsed approval."""
    now = _now()
    rows = (await db.execute(select(RepairProposal).where(  # only an approval has an expiry, and it keeps it once lapsed
        RepairProposal.source_id == source_id, RepairProposal.expires_at.is_not(None),
        RepairProposal.ledger_hash.is_not(None)))).scalars().all()
    in_force, lapsed = {}, set()
    for r in rows:
        sig = (r.repair_type, r.column_name, r.param)
        if r.status == APPROVED and r.expires_at >= now:
            in_force[sig] = {"proposal_id": r.id, "decided_by": r.decided_by, "decided_at": _iso(r.decided_at),
                             "expires_at": _iso(r.expires_at)}
        else:
            lapsed.add(sig)
    return Approvals(in_force, frozenset(lapsed))


async def end_approvals(db: AsyncSession, source_id: str) -> int:
    """End every approval of ``source_id``, because its baseline is about to be replaced, and say how many were in
    force. An approval vouches for a repair that brings the feed back to the baseline the person knew; against another
    one the same factor can restore another currency. They end as if their time were over, so the next batch that needs
    one asks a person again."""
    await settle(db, RepairProposal.source_id == source_id)
    being_recorded = and_(RepairProposal.ledger_hash.is_(None), RepairProposal.expires_at.is_not(None))
    rows = (await db.execute(select(RepairProposal).where(
        RepairProposal.source_id == source_id, or_(RepairProposal.status == APPROVED, being_recorded)))).scalars().all()
    ended = 0
    for p in rows:
        if p.status == APPROVED:
            ended += await _replace(db, p, status=EXPIRED, expires_at=_now())
        else:  # its own request finds the approval gone, and says so (``decide``)
            await _replace(db, p, **_UNDECIDED)
    return ended


# ── what a person does to them ───────────────────────────────────────────────────────────

def _unrecorded(p: RepairProposal) -> bool:
    return p.decided_at is not None and p.ledger_hash is None


def _decision(p: RepairProposal) -> str:
    """The last decision on ``p``. Only an approval has an expiry, and until the ledger has it the status says what
    held before."""
    return APPROVED if p.expires_at is not None else p.status


async def _replace(db: AsyncSession, p: RepairProposal, **values: Any) -> bool:
    """Write ``values`` to the proposal if it still carries the decision ``p`` was read with, read ``p`` back either
    way, and say whether they were written. The test is part of the UPDATE, so of two people deciding at once one wins,
    and a request that stalled cannot write over a later decision."""
    same_decision = (RepairProposal.decided_at.is_(None) if p.decided_at is None
                     else RepairProposal.decided_at == p.decided_at)
    done = await db.execute(update(RepairProposal).where(
        RepairProposal.id == p.id, RepairProposal.status == p.status, same_decision).values(**values))
    await db.commit()
    await db.refresh(p)
    return done.rowcount == 1


async def decide(db: AsyncSession, p: RepairProposal, *, to: str, allowed_from: Iterable[str], who: str,
                 note: Optional[str], expires_at: Optional[datetime] = None) -> None:
    """Make a person's decision on ``p``, exactly once, and chain it into the audit ledger.

    Raises ``DecisionRefused`` if the proposal does not take it, and ``DecisionNotRecorded`` for an approval the ledger
    does not have: one that nobody can find in the audit trail must not change what UASR does to the next batch. A
    rejection or a revoke the ledger does not have yet returns like any other, with ``ledger_hash`` null."""
    await settle(db, RepairProposal.id == p.id)
    before = {name: getattr(p, name) for name in _DECISION}
    if _unrecorded(p):  # the ledger has the decisions on a proposal in the order they were made
        raise DecisionRefused(_BEING_RECORDED)
    if p.status not in allowed_from:
        raise DecisionRefused(f"is '{p.status}', so it cannot be {to}")
    if not await _replace(db, p, status=p.status if to == APPROVED else to, decided_by=who, decision_note=note,
                          decided_at=_now(), expires_at=expires_at, ledger_hash=None):
        raise DecisionRefused(_BEING_RECORDED if _unrecorded(p) else f"is now '{p.status}': someone else decided first")

    record_hash, absent = None, False
    try:
        record_hash = await _write_record(p)
    except Exception as exc:
        logger.exception("the audit ledger did not confirm the '%s' decision on proposal %s", to, p.id)
        try:  # the ledger may hold it all the same: its answer came too late, or was lost
            record_hash = await _find_record(p)
            absent = record_hash is None and not isinstance(exc, asyncio.TimeoutError)
        except Exception:
            logger.exception("the audit ledger cannot be asked for the decision on proposal %s either", p.id)

    if record_hash is not None:
        if not await _replace(db, p, status=to, ledger_hash=record_hash):
            raise DecisionRefused("changed while the decision was being recorded; look at it again")
    elif to == APPROVED:
        if absent:
            await _replace(db, p, **before)
            raise DecisionNotRecorded("The audit ledger could not record the approval, so it was not made; try again")
        raise DecisionNotRecorded(
            "The audit ledger did not answer in time, so the approval is not in force. If the ledger did record it, it "
            "takes effect once UASR finds it there; look at the proposal again in a minute")


async def settle(db: AsyncSession, *where: Any) -> None:
    """Bring the proposals ``where`` selects up to date: lapse the approvals whose time is over, and finish the
    decisions whose request ended before the ledger's record was on the row (``UNRECORDED_AFTER``).

    If the ledger has such a decision, it counts from here on. If not, an approval never was one, and the proposal waits
    for a person again; a rejection or a revoke has been holding since it was made, and is chained now. Everything that
    lists, counts or decides on proposals calls this first."""
    now = _now()
    rows = (await db.execute(select(RepairProposal).where(*where, or_(
        and_(RepairProposal.status == APPROVED, RepairProposal.expires_at < now),
        and_(RepairProposal.ledger_hash.is_(None), RepairProposal.decided_at < now - UNRECORDED_AFTER),
    )).order_by(RepairProposal.decided_at).limit(MAX_PER_BATCH))).scalars().all()
    for p in rows:
        if not _unrecorded(p):
            await _replace(db, p, status=EXPIRED)
            continue
        decision = _decision(p)
        try:
            record_hash = await _find_record(p)
            if record_hash is None and decision != APPROVED:
                record_hash = await _write_record(p)
        except Exception:
            logger.exception("the audit ledger does not answer, so the '%s' decision on proposal %s stays unrecorded for "
                             "now", decision, p.id)
            return
        await _replace(db, p, **(_UNDECIDED if record_hash is None else {"status": decision, "ledger_hash": record_hash}))


# ── the audit ledger ─────────────────────────────────────────────────────────────────────

def _ledger_entry(p: RepairProposal) -> Dict[str, Any]:
    """The decision ``p`` carries, as a record in the chain of the tenant that owns the source (a source no tenant owns
    has its own chain, ``unscoped``, as its receipts do). Built from the row alone, so the record can be looked up, or
    written late, by a request that did not make the decision.

    The repair's identity and the decision go in; the note goes in as a digest, because free text can carry anything."""
    tenant = source_tenant(p.source_id)
    own = p.source_id if tenant is None else p.source_id.split(SEPARATOR, 1)[1]
    body = {
        "proposal_id": p.id, "source_id": own,
        "repair": {"type": p.repair_type, "column": p.column_name, "param": p.param},
        "decision": _decision(p), "decided_by": p.decided_by, "decided_at": _iso(p.decided_at),
        "note_sha256": sha256_of(p.decision_note or ""), "expires_at": _iso(p.expires_at),
    }
    return {
        "tenant_id": tenant or "unscoped", "kind": KIND_DECISION, "subject_id": own, "subject_type": "uasr_source",
        "preparer_id": p.decided_by, "cert_hash": sha256_of(body), "input_fingerprint": sha256_of(p.proof or {}),
        "payload": body, "decided_at": body["decided_at"],
    }


async def _write_record(p: RepairProposal) -> str:
    record = await asyncio.wait_for(
        audit_ledger.append_audit_with_retry(**_ledger_entry(p)), LEDGER_TIMEOUT_SECONDS)
    return record.record_hash


async def _find_record(p: RepairProposal) -> Optional[str]:
    entry = _ledger_entry(p)
    record = await asyncio.wait_for(
        audit_ledger.record_for_cert(entry["tenant_id"], entry["cert_hash"]), LEDGER_TIMEOUT_SECONDS)
    return record.record_hash if record else None
