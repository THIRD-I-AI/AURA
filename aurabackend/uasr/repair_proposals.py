"""Proposals: repairs a batch supports but cannot prove, waiting for a person (ADR-002, phase 2c).

A unit change that arrives in whole units (integer cents) restores exactly whatever the factor behind it, and an
exchange rate rounded to whole units looks the same, so no batch can prove it (``actuator_agent._in_whole_units``).
``RecoveryLoop.prove_repairs`` holds such a batch and names the repair. This module keeps what it named, once per
source and repair rather than once per batch, so that a person can decide on it and the decision outlives the batch
that raised it.

Approving a proposal authorizes exactly one repair for exactly one source. It applies nothing by itself and is not a
standing transform: every heal still proves the repair on its own batch (``prove_repairs`` re-runs the scale proof,
waiving only the whole-unit mean test, because the person has answered the question that test asks), the canary
watches it, and revoking it ends it.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from sqlalchemy import and_, case, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from shared import audit_ledger

from .models import ProvenRepair, RepairProposal
from .receipts import LEDGER_TIMEOUT_SECONDS, sha256_of
from .repair_canary import Signature, repair_signature
from .tenancy import SEPARATOR

PENDING, APPROVED, REJECTED, REVOKED, EXPIRED = "pending", "approved", "rejected", "revoked", "expired"
STATUSES = (PENDING, APPROVED, REJECTED, REVOKED, EXPIRED)

# An approval vouches that the feed is in this unit AND this currency, and nothing in a batch can tell a rate near 1 from
# the unit change, so it lapses: a person confirms again, or the repair goes back to being proposed. The default is a
# quarter; the longest a person may grant is a year.
DEFAULT_EXPIRY_DAYS = 90
MAX_EXPIRY_DAYS = 365

# What a person may do to a proposal in each status. A rejected, revoked or expired proposal can be approved (the person
# changed their mind, the feed did, or the approval lapsed); an approved one is ended with a revoke or renewed once it
# lapses, not approved a second time.
APPROVE_FROM = (PENDING, REJECTED, REVOKED, EXPIRED)
REJECT_FROM = (PENDING,)
REVOKE_FROM = (APPROVED,)

# The audit ledger kind of a person's decision on a proposal; the heal receipts are ``uasr.heal``.
KIND_DECISION = "uasr.repair_decision"

# A decision is claimed first and chained into the audit ledger second, so an approval is without its ledger record for
# as long as that write takes. One still without it after this long was abandoned (the process died in between).
UNRECORDED_AFTER = timedelta(seconds=2 * LEDGER_TIMEOUT_SECONDS)

# A batch that changes the unit of hundreds of columns files at most this many proposals; the rest are held all
# the same, with the reason, and are filed by the next batch.
MAX_PER_BATCH = 100


def _now() -> datetime:
    """UTC without a timezone, as the columns read back (NaiveUTCDateTime): SQLAlchemy also compares them in Python."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def summary_of(column: str, proof: Mapping[str, Any]) -> str:
    return f"column '{column}' changed units by a factor of {float(proof.get('factor') or 0):g}: restoring it is proposed"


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
    return {
        "type": p.repair_type, "column": p.column_name, "proof": p.proof or {},
        "proposal_id": p.id, "status": p.status, "times_seen": p.times_seen,
        "decided_by": p.decided_by, "decided_at": _iso(p.decided_at), "expires_at": _iso(p.expires_at),
    }


async def _find(db: AsyncSession, source_id: str, repair_type: str, column: str, param: str) -> Optional[RepairProposal]:
    return (await db.execute(select(RepairProposal).where(
        RepairProposal.source_id == source_id, RepairProposal.repair_type == repair_type,
        RepairProposal.column_name == column, RepairProposal.param == param))).scalar_one_or_none()


async def record(db: AsyncSession, source_id: str, proposals: Sequence[ProvenRepair], *, rows_held: int,
                 batch_id: str, recovery_id: str) -> List[RepairProposal]:
    """File the repairs a batch proposed: a new proposal for each repair this source has not met, and for one it
    has, a count of the batch and the batch's proof. A person's decision is never touched here. An approval that
    lapsed is no longer one, and one that never reached the audit ledger never was, so the batch that needs it puts the
    proposal back to pending: that is what a run counts and the list shows, and the proposal still says whose approval
    it was, and when."""
    out: List[RepairProposal] = []
    now = _now()
    no_approval = or_(RepairProposal.status == EXPIRED, and_(
        RepairProposal.status == APPROVED, RepairProposal.ledger_hash.is_(None),
        RepairProposal.decided_at < now - UNRECORDED_AFTER))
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
            status=case((no_approval, PENDING), else_=RepairProposal.status),
            times_seen=RepairProposal.times_seen + 1, rows_held=rows_held, proof=dict(repair.proof),
            last_batch_id=batch_id, last_recovery_id=recovery_id, last_seen_at=now))
        await db.commit()
        await db.refresh(row)
        out.append(row)
    return out


async def approvals(db: AsyncSession, source_id: str) -> Dict[Signature, Dict[str, Any]]:
    """The repairs a person has approved for ``source_id`` and that have not lapsed, by signature, with who approved
    them, when, and until when. An approval counts from the moment the audit ledger has it, not from the claim: one that
    could still be taken back must not repair a batch. A lapsed approval is marked ``expired`` here, where it is read,
    and goes back to pending when a batch needs it (``record``).

    Every drifted heal calls this on a session it keeps open while it proves the repairs, so it writes only when an
    approval has lapsed, and commits that at once: an UPDATE that matches nothing still takes SQLite's write lock,
    and held through the heal it kept the canary from persisting a rollback (BUG-347's class)."""
    now = _now()
    rows = (await db.execute(select(RepairProposal).where(
        RepairProposal.source_id == source_id, RepairProposal.status == APPROVED,
        RepairProposal.ledger_hash.is_not(None)))).scalars().all()
    lapsed = {r.id for r in rows if r.expires_at is not None and r.expires_at < now}
    if lapsed:
        await db.execute(update(RepairProposal).where(
            RepairProposal.id.in_(lapsed), RepairProposal.status == APPROVED,
            RepairProposal.expires_at < now).values(status=EXPIRED))
        await db.commit()
    return {(r.repair_type, r.column_name, r.param): {
        "proposal_id": r.id, "decided_by": r.decided_by, "decided_at": _iso(r.decided_at),
        "expires_at": _iso(r.expires_at)} for r in rows if r.id not in lapsed}


async def claim(db: AsyncSession, proposal_id: str, *, to: str, allowed_from: Iterable[str], who: str,
                note: Optional[str], owned: Any = None, expires_at: Optional[datetime] = None) -> bool:
    """Move a proposal to ``to`` exactly once. The status test is part of the UPDATE, so two people deciding at
    once cannot both win; ``owned`` limits it to the caller's tenant (the same rule as a recovery's decision). The
    decision has no ledger record yet: ``confirm`` it, or ``revert`` it. Until then a second decision is refused, so
    the ledger has them in the order they were made."""
    now = _now()
    stmt = update(RepairProposal).where(
        RepairProposal.id == proposal_id, RepairProposal.status.in_(tuple(allowed_from)),
        or_(RepairProposal.decided_at.is_(None), RepairProposal.ledger_hash.is_not(None),
            RepairProposal.decided_at < now - UNRECORDED_AFTER))
    if owned is not None:
        stmt = stmt.where(owned)
    won = await db.execute(stmt.values(
        status=to, decided_by=who, decision_note=note, decided_at=now, expires_at=expires_at, ledger_hash=None))
    await db.commit()
    return won.rowcount == 1


async def confirm(db: AsyncSession, proposal_id: str, ledger_hash: str) -> None:
    """The audit ledger has the decision: this is where an approval takes effect."""
    await db.execute(update(RepairProposal).where(RepairProposal.id == proposal_id).values(ledger_hash=ledger_hash))
    await db.commit()


async def revert(db: AsyncSession, proposal_id: str, *, was: Dict[str, Any]) -> None:
    """Put a proposal back as it was before a decision that could not be recorded."""
    await db.execute(update(RepairProposal).where(RepairProposal.id == proposal_id).values(**was))
    await db.commit()


async def get(db: AsyncSession, proposal_id: str) -> Optional[RepairProposal]:
    return (await db.execute(select(RepairProposal).where(RepairProposal.id == proposal_id))).scalar_one_or_none()


async def record_decision(tenant_id: Optional[str], p: RepairProposal, decision: str, who: str,
                          note: Optional[str]) -> Dict[str, Any]:
    """Chain a person's decision on a proposal into the tenant's audit ledger, as a receipt is.

    An approval changes what UASR does to the next batch on its own, so the record of who approved what, and
    when, is part of the audit trail: the repair's identity and the decision go in, the note goes in as a
    digest (free text can carry anything). Raises when the ledger cannot take it in time; the caller then does
    not make the decision (``service._decide_proposal``)."""
    own = p.source_id.split(SEPARATOR, 1)[1] if tenant_id and p.source_id.startswith(tenant_id + SEPARATOR) else p.source_id
    body = {
        "proposal_id": p.id, "source_id": own,
        "repair": {"type": p.repair_type, "column": p.column_name, "param": p.param},
        "decision": decision, "decided_by": who, "decided_at": _iso(p.decided_at), "note_sha256": sha256_of(note or ""),
        "expires_at": _iso(p.expires_at),
    }
    record = await asyncio.wait_for(audit_ledger.append_audit_with_retry(
        tenant_id=tenant_id or "unscoped", kind=KIND_DECISION, subject_id=own, subject_type="uasr_source",
        preparer_id=who, cert_hash=sha256_of(body), input_fingerprint=sha256_of(p.proof or {}),
        payload=body, decided_at=body["decided_at"],
    ), LEDGER_TIMEOUT_SECONDS)
    return {"seq": record.seq, "record_hash": record.record_hash, "cert_hash": record.cert_hash}
