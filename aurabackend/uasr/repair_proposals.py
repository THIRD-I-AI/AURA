"""Proposals: repairs a batch supports but cannot prove, waiting for a person (ADR-002, phase 2c).

A unit change can arrive in values that restore exactly whatever the factor behind them (integer cents), and an
exchange rate near it looks the same, so no batch can prove it (``actuator_agent._rate_not_excluded``).
``RecoveryLoop.prove_repairs`` holds such a batch and names the repair. This module keeps what it named, once per
source and repair rather than once per batch, so that a person can decide on it and the decision outlives the batch
that raised it.

Approving a proposal authorizes exactly one repair for exactly one source, measured against exactly one baseline. It
applies nothing by itself and is not a standing transform: every heal still proves the repair on its own batch
(``prove_repairs`` re-runs the scale proof, waiving only the mean test, because the person has answered the question
that test asks), the canary watches it, and revoking it ends it.

Batches, people and new baselines all change where a proposal stands, none of them waits for the others, and there can
be several instances of the service. So nobody writes a status. Batches write the ``RepairProposal`` row, a person adds
a ``RepairDecision``, a baseline has a name of its own (``ColumnDistribution.identity``), and ``status_of`` reads the
status from the three.

A decision is saved first and chained into the audit ledger second (``settle``). A rejection or a revoke, which only
stops a repair, holds once it is saved; an approval holds once the ledger has it. What the ledger could not take is
chained by whoever comes next, and since it takes each decision once (``append_audit(once=True)``) it does not matter
how many try.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, FrozenSet, List, Mapping, NamedTuple, Optional, Sequence

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from shared import audit_ledger
from shared.logging_config import get_logger

from .actuator_agent import _RATE_MEAN_Z
from .models import ProvenRepair, RepairDecision, RepairProposal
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

# The audit ledger kind of a person's decision on a proposal; the heal receipts are ``uasr.heal``.
KIND_DECISION = "uasr.repair_decision"

# A batch that changes the unit of hundreds of columns files at most this many, those nobody has seen yet first, so the
# batches after it reach the rest. All of them are held, with the reason.
MAX_PER_BATCH = 100


class DecisionRefused(Exception):
    """The proposal does not take this decision now. The text completes "Proposal 'x' ..."."""


class DecisionNotRecorded(Exception):
    """An approval is saved, but the audit ledger does not have it yet, so it is not in force. It need not be the one
    just asked for: until the ledger has it, no other approval against the same baseline is taken."""

    def __init__(self, waiting: RepairDecision) -> None:
        super().__init__(f"The approval by {waiting.decided_by} until {waiting.expires_at:%Y-%m-%d} is saved, but the audit "
                         "ledger has not recorded it, so it is not in force yet. It takes effect by itself once the ledger "
                         "has it; look at the proposal again in a minute")


class Approvals(NamedTuple):
    """What people have decided about one source's repairs, as its next batch needs to know it."""
    in_force: Dict[Signature, Dict[str, Any]]  # who approved the repair, when, until when, and against which baseline
    lapsed: FrozenSet[Signature]  # approved once, and nobody has decided on it since its time was over
    declined: FrozenSet[Signature]  # rejected or revoked, and nobody has approved it since


def _now() -> datetime:
    """UTC without a timezone, as the columns read back (NaiveUTCDateTime): they are also compared in Python."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ── where a proposal stands ──────────────────────────────────────────────────────────────

def _holding(p: RepairProposal) -> Optional[RepairDecision]:
    """The decision that holds: the last one, but an approval only once the ledger has it. Until then what held before
    it still does, so an approval that lapsed is not forgotten while its renewal waits."""
    return next((d for d in reversed(p.decisions) if d.decision != APPROVED or d.ledger_hash), None)


def _approval_ended(d: RepairDecision, baseline: Optional[str]) -> Optional[str]:
    """Why an approval no longer holds: ``lapsed``, or ``new_baseline`` (its ``expires_at`` can then still be ahead)."""
    if d.decision != APPROVED or not d.ledger_hash:
        return None
    if d.expires_at < _now():
        return "lapsed"
    return None if d.baseline == baseline else "new_baseline"


def status_of(p: RepairProposal, baseline: Optional[str]) -> str:
    """Where ``p`` stands while the baseline of its column is ``baseline``. An approval that ended leaves the proposal
    ``expired`` until a batch needs the repair again, which is what makes it ``pending``: that is what a run counts and
    a person is asked about."""
    d = _holding(p)
    if d is None:
        return PENDING
    if d.decision != APPROVED:
        return d.decision
    if _approval_ended(d, baseline) is None:
        return APPROVED
    asked_again = p.last_seen_at > d.expires_at or (p.proof or {}).get("baseline") != d.baseline
    return PENDING if asked_again else EXPIRED


def _warning(proof: Mapping[str, Any]) -> Optional[str]:
    """What to check before approving a repair whose batch the mean test refuses. Only an approval that ended brings
    such a batch here, and the feed may have changed currency since it was given."""
    mean_z = float(proof.get("mean_z") or 0)
    if mean_z <= _RATE_MEAN_Z:
        return None
    return (f"The last batch's mean is {mean_z:.1f} standard errors from the baseline's, as after a currency conversion: "
            "check the currency before you approve this.")


def summary_of(column: str, proof: Mapping[str, Any]) -> str:
    text = f"column '{column}' changed units by a factor of {float(proof.get('factor') or 0):g}: restoring it is proposed"
    warning = _warning(proof)
    return f"{text}. {warning}" if warning else text


def _effect(column: str, proof: Mapping[str, Any]) -> str:
    """What approving it does to the data, worded as the Healing Queue words a recovery's (``models.shim_effect``)."""
    factor = float(proof["factor"])
    step = f"Divides '{column}' by {factor:g}" if factor >= 1 else f"Multiplies '{column}' by {1 / factor:g}"
    return f"{step} in every load that fits the history afterwards."


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def _last_decision(p: RepairProposal, baseline: Optional[str]) -> Dict[str, Any]:
    """Who decided last, and when. While an approval waits for the ledger (``serialize``'s ``ledger_hash`` is null) the
    status is still the one from before it."""
    if not p.decisions:
        return dict.fromkeys(("decided_by", "decided_at", "expires_at", "approval_ended"))
    d = p.decisions[-1]
    return {"decided_by": d.decided_by, "decided_at": _iso(d.decided_at), "expires_at": _iso(d.expires_at),
            "approval_ended": _approval_ended(d, baseline)}


def serialize(p: RepairProposal, baseline: Optional[str]) -> Dict[str, Any]:
    proof = p.proof or {}
    last = p.decisions[-1] if p.decisions else None
    warning = _warning(proof)
    return {
        "id": p.id,
        "source_id": p.source_id,
        "repair": {"type": p.repair_type, "column": p.column_name, "factor": proof.get("factor")},
        "status": status_of(p, baseline),
        "summary": summary_of(p.column_name, proof),
        "effect": _effect(p.column_name, proof),
        "times_seen": p.times_seen,
        "rows_held": p.rows_held,
        "proof": proof,
        "first_seen_at": _iso(p.first_seen_at),
        "last_seen_at": _iso(p.last_seen_at),
        "last_batch_id": p.last_batch_id,
        "last_recovery_id": p.last_recovery_id,
        **_last_decision(p, baseline),
        "decision_note": last.note if last else None,
        "ledger_hash": last.ledger_hash if last else None,
        **({"warning": warning} if warning else {}),
    }


def as_repair(p: RepairProposal) -> Dict[str, Any]:
    """The proposal as an entry of a heal response's ``proposed_repairs``: the repair, and what to do about it. Its
    status is the one against the baseline the batch was just measured against, which its proof names."""
    proof = p.proof or {}
    baseline, warning = proof.get("baseline"), _warning(proof)
    return {
        "type": p.repair_type, "column": p.column_name, "proof": proof,
        "proposal_id": p.id, "status": status_of(p, baseline), "times_seen": p.times_seen,
        **_last_decision(p, baseline),
        **({"warning": warning} if warning else {}),
    }


async def get(db: AsyncSession, proposal_id: str) -> Optional[RepairProposal]:
    return (await db.execute(select(RepairProposal).where(RepairProposal.id == proposal_id))).scalar_one_or_none()


# ── what a batch does to them ────────────────────────────────────────────────────────────

async def record(db: AsyncSession, source_id: str, proposals: Sequence[ProvenRepair], *, rows_held: int,
                 batch_id: str, recovery_id: str) -> List[RepairProposal]:
    """File the repairs a batch proposed: a new proposal for each repair this source has not met, and for one it
    has, a count of the batch and the batch's proof."""
    raised = {sig: r for r in proposals if (sig := repair_signature(r.type, r.column, r.proof)) is not None}
    known: Dict[Signature, str] = {(kind, column, param): id_ for id_, kind, column, param in (await db.execute(
        select(RepairProposal.id, RepairProposal.repair_type, RepairProposal.column_name, RepairProposal.param)
        .where(RepairProposal.source_id == source_id))).all()}
    now, ids = _now(), []
    for sig in sorted(raised, key=known.__contains__)[:MAX_PER_BATCH]:
        kind, column, param = sig
        seen = {"proof": dict(raised[sig].proof), "rows_held": rows_held, "last_batch_id": batch_id,
                "last_recovery_id": recovery_id, "last_seen_at": now}
        if sig not in known:
            new = RepairProposal(id=uuid.uuid4().hex[:16], source_id=source_id, repair_type=kind, column_name=column,
                                 param=param, times_seen=1, first_seen_at=now, **seen)
            ids.append(new.id)
            db.add(new)
            try:
                await db.commit()
                continue
            except IntegrityError:  # another process filed the same repair between the read and the write
                await db.rollback()
                ids[-1] = known[sig] = (await db.execute(select(RepairProposal.id).where(
                    RepairProposal.source_id == source_id, RepairProposal.repair_type == kind,
                    RepairProposal.column_name == column, RepairProposal.param == param))).scalar_one()
        else:
            ids.append(known[sig])
        # Counted in SQL, not read and written back: two heals of one source are serialised by the canary lock, but
        # a count that two processes could lose is not a count.
        await db.execute(update(RepairProposal).where(RepairProposal.id == known[sig]).values(
            times_seen=RepairProposal.times_seen + 1, **seen))
        await db.commit()
    filed = {p.id: p for p in (await db.execute(select(RepairProposal).where(RepairProposal.id.in_(ids))
                                                .execution_options(populate_existing=True))).scalars()}
    return [filed[id_] for id_ in ids]


async def approvals(db: AsyncSession, source_id: str) -> Approvals:
    """The repairs people decided on for ``source_id``. Each one in force names the baseline it was given for, and whoever
    proves a batch compares it with the baseline the batch is measured against (``RecoveryLoop._prove_repairs``).

    Reads only. Every drifted heal calls this on a session it keeps open while it proves the repairs, and a write here,
    even one that matches no row, would hold SQLite's write lock through the heal and keep the canary from persisting a
    rollback (BUG-347's class)."""
    rows = (await db.execute(select(RepairProposal).where(
        RepairProposal.source_id == source_id, RepairProposal.decisions.any())
        .execution_options(populate_existing=True))).scalars().all()
    now = _now()
    in_force, lapsed, declined = {}, set(), set()
    for p in rows:
        d = _holding(p)
        if d is None:
            continue
        sig = (p.repair_type, p.column_name, p.param)
        if d.decision != APPROVED:
            declined.add(sig)
        elif d.expires_at >= now:
            in_force[sig] = {"proposal_id": p.id, "decided_by": d.decided_by, "decided_at": _iso(d.decided_at),
                             "expires_at": _iso(d.expires_at), "baseline": d.baseline}
        else:
            lapsed.add(sig)
    return Approvals(in_force, frozenset(lapsed), frozenset(declined))


# ── what a person does to them ───────────────────────────────────────────────────────────

async def decide(db: AsyncSession, p: RepairProposal, *, to: str, who: str, note: Optional[str],
                 baseline: Optional[str], expires_in: Optional[timedelta] = None) -> None:
    """Make a person's decision on ``p`` while the baseline of its column is ``baseline``, and chain it into the ledger.

    A rejected, revoked or expired proposal can be approved: the person changed their mind, the feed did, or the approval
    ended. An approval in force is ended with a revoke, not approved a second time.

    Raises ``DecisionRefused`` if the proposal does not take the decision, and ``DecisionNotRecorded`` for an approval
    the ledger does not have: one that nobody can find in the audit trail must not change what UASR does to the next
    batch. A rejection or a revoke the ledger does not have yet returns like any other, with ``ledger_hash`` null."""
    waited = p.decisions[-1] if p.decisions and _waits(p.decisions[-1]) else None
    retried = waited is not None and (waited.decided_by, waited.note, waited.expires_at - waited.decided_at) == (
        who, note, expires_in)
    await settle(db, RepairDecision.proposal_id == p.id)
    await db.refresh(p)
    status, last = status_of(p, baseline), p.decisions[-1] if p.decisions else None
    if to == APPROVED:
        if last is not None and _waits(last) and last.baseline == baseline:
            raise DecisionNotRecorded(last)
        if retried and status == APPROVED:
            return  # they made this very approval before and were told that it was not in force yet; now it is
        allowed = status != APPROVED
    elif to == REJECTED:
        allowed = status == PENDING
    else:  # an approval can be revoked before it holds, and while another baseline keeps it from holding
        allowed = last is not None and last.decision == APPROVED and last.expires_at >= _now()
    if not allowed:
        raise DecisionRefused(f"is '{status}', so it cannot be {to}")
    if to == APPROVED and (p.proof or {}).get("baseline") != baseline:
        raise DecisionRefused("was measured against a baseline that has been replaced since, so it cannot be approved: the "
                              "next batch that needs the repair proposes it again")

    now = _now()
    made = RepairDecision(
        id=uuid.uuid4().hex[:16], proposal_id=p.id, source_id=p.source_id, seq=last.seq + 1 if last else 1, decision=to,
        decided_by=who, note=note, decided_at=now, expires_at=now + expires_in if expires_in else None,
        baseline=baseline if to == APPROVED else None, proof_sha256=sha256_of(p.proof or {}))
    db.add(made)
    try:
        await db.commit()
    except IntegrityError:  # two people decided on what they both saw, and the other one's decision has this number
        await db.rollback()
        raise DecisionRefused("was decided on by someone else at the same time; look at it again") from None
    await settle(db, RepairDecision.proposal_id == made.proposal_id)
    await db.refresh(p)
    if p.decisions[-1].id != made.id:
        raise DecisionRefused("was decided on again while this decision was being recorded; look at it again")
    if _waits(p.decisions[-1]):
        raise DecisionNotRecorded(p.decisions[-1])


def _waits(d: RepairDecision) -> bool:
    """An approval the ledger does not have yet."""
    return d.decision == APPROVED and d.ledger_hash is None


async def settle(db: AsyncSession, *where: Any) -> None:
    """Chain the decisions ``where`` selects that the audit ledger does not have yet, each proposal's in the order they
    were made. Whoever proves a batch, lists proposals or decides on one calls this first, so a decision made while the
    ledger was away is on record as soon as anybody needs it and the ledger is back."""
    rows = (await db.execute(
        select(RepairProposal, RepairDecision).join(RepairDecision, RepairDecision.proposal_id == RepairProposal.id)
        .where(RepairDecision.ledger_hash.is_(None), *where)
        .order_by(RepairDecision.proposal_id, RepairDecision.seq))).all()
    for p, d in rows:
        try:
            chained = await asyncio.wait_for(
                audit_ledger.append_audit_with_retry(**_ledger_entry(p, d), once=True), LEDGER_TIMEOUT_SECONDS)
        except Exception:
            logger.exception("the audit ledger did not confirm the '%s' decision on proposal %s; it is chained later",
                             d.decision, p.id)
            return
        d.ledger_hash = chained.record_hash
        await db.commit()


def _ledger_entry(p: RepairProposal, d: RepairDecision) -> Dict[str, Any]:
    """``d`` as a record in the chain of the tenant that owns the source (a source no tenant owns has its own chain,
    ``unscoped``, as its receipts do). Built from what never changes, so whoever chains it writes the same record.

    The repair's identity and the decision go in; the note goes in as a digest, because free text can carry anything."""
    tenant = source_tenant(p.source_id)
    own = p.source_id if tenant is None else p.source_id.split(SEPARATOR, 1)[1]
    body = {
        "proposal_id": p.id, "source_id": own,
        "repair": {"type": p.repair_type, "column": p.column_name, "param": p.param},
        "seq": d.seq, "decision": d.decision, "decided_by": d.decided_by, "decided_at": _iso(d.decided_at),
        "note_sha256": sha256_of(d.note or ""), "expires_at": _iso(d.expires_at), "baseline": d.baseline,
    }
    return {
        "tenant_id": tenant or "unscoped", "kind": KIND_DECISION, "subject_id": own, "subject_type": "uasr_source",
        "preparer_id": d.decided_by[:128],  # the ledger's column; the payload has all of it
        "cert_hash": sha256_of(body), "input_fingerprint": d.proof_sha256, "payload": body,
        "decided_at": body["decided_at"],
    }
