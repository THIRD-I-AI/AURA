"""Kafka MAPE-K path DB persistence -- a DriftEvent + RecoveryRecord row
per recovery attempt, mirroring exactly what ``POST /uasr/ingest`` does
for the HTTP path (uasr/service.py's ``ingest_batch``).

Before this existed, the Kafka MAPE-K worker fed the in-memory
``HealingMetricTracker`` (for /uasr/metrics dashboards and cross-source
correlation's sibling lookup, which is tracker-based, not DB-based) but
never wrote a row to the DB -- a Kafka-path recovery was invisible to
``GET /uasr/recovery/*``, the Healing Queue UI, and any tooling that
reads recovery history from the DB.

Deliberately its own module, not part of ``uasr/mapek_worker.py``: this
needs only ``uasr.db``/``uasr.models`` (SQLAlchemy models, no side
effects at import time). ``mapek_worker.py`` transitively imports
``RecoveryLoop`` -> the reflector/actuator agents -> an LLM-provider
client, and combining an import of that chain with a test module's own
async DB engine reproducibly hung the interpreter at process exit
(confirmed via isolated repro). Keeping the DB-write logic import-light
means it can be exercised in tests -- or reused anywhere else DB-only
persistence is needed -- without ever pulling in agent/LLM machinery.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .db import get_session, get_session_factory
from .models import (
    BatchPayload,
    DriftDetectionResult,
    DriftEvent,
    RecoveryLoopResult,
    RecoveryRecord,
    RecoveryStatus,
    StandingRepairs,
    shim_effect,
)

logger = logging.getLogger("uasr.recovery_persistence")


async def _waiting(db: AsyncSession, rec: RecoveryRecord) -> List[RecoveryRecord]:
    """The other repairs of ``rec``'s source that wait for a person, oldest first."""
    return list((await db.execute(
        select(RecoveryRecord).where(
            RecoveryRecord.source_id == rec.source_id,
            RecoveryRecord.status == RecoveryStatus.PENDING_APPROVAL.value,
            RecoveryRecord.id != rec.id,
        ).order_by(RecoveryRecord.created_at.asc())
    )).scalars().all())


def _same_repair(a: RecoveryRecord, b: RecoveryRecord) -> bool:
    return (shim_effect(a.shim_code) or a.shim_code) == (shim_effect(b.shim_code) or b.shim_code)


def _close(rec: RecoveryRecord, note: str) -> None:
    """Take ``rec`` out of the queue without a decision of its own."""
    rec.status = RecoveryStatus.DETECTED.value
    rec.decision_note = note
    rec.completed_at = datetime.now(timezone.utc)


async def file_recovery(db: AsyncSession, rec: RecoveryRecord) -> RecoveryRecord:
    """Commit ``rec`` and return the record a person decides on: ``rec``, or one that already waits.

    BUG-653: every faulty batch proposes the repair it needs, so a source that kept failing filed a copy
    per batch, and approving the copies ran the repair once per copy: three times "divide by 2"."""
    first = None
    if rec.status == RecoveryStatus.PENDING_APPROVAL.value:
        first = next((other for other in await _waiting(db, rec) if _same_repair(other, rec)), None)
    if first is not None:
        _close(rec, f"The same repair already waits for a decision, as {first.id}.")
    db.add(rec)
    await db.commit()
    return first or rec


async def close_answered(db: AsyncSession, rec: RecoveryRecord) -> None:
    """Take out of the queue what the decision on ``rec`` answers too. The caller commits.

    Copies of the same repair in any case. After an approval every other repair of the source as well: each
    was worked out from data that the approved one changes from now on. The next faulty batch proposes again
    what the source still needs."""
    approved = rec.status == RecoveryStatus.DEPLOYED.value
    for other in await _waiting(db, rec):
        if approved or _same_repair(other, rec):
            _close(other, f"Closed with the decision on {rec.id}.")


async def persist_recovery_row(
    batch: BatchPayload,
    drift: DriftDetectionResult,
    recovery: RecoveryLoopResult,
    *,
    return_row: bool = False,
) -> Optional[Tuple[AsyncSession, RecoveryRecord]]:
    """Persist a DriftEvent + RecoveryRecord for one recovery attempt.

    Called for every recovery attempt (deployed, pending, failed,
    escalated), not just successful ones -- parity with the HTTP path,
    which persists a record for every outcome.

    Best-effort: a DB hiccup here must not crash message processing --
    the in-memory tracker (updated separately) keeps the loop's own
    decision-making unaffected either way.

    ``return_row=True`` returns the just-committed ``(db, recovery_rec)``
    instead of closing out silently -- the caller wanted a live session and
    row it can go on to mutate (candidate #5's cross-source auto-heal, which
    needs to update THIS row in place if a borrowed sibling shim resolves
    the failure, not insert a second one). That path deliberately does NOT
    use ``get_session()`` -- its ``async for db in get_session(): ...;
    break/return`` shape abandons the underlying generator mid-iteration,
    and the generator's own ``finally: await session.close()`` then only
    runs later, whenever something eventually GCs and ``.aclose()``s it.
    That deferred close raced this function's own already-open sessions for
    the same SQLite file and hit "database is locked" (reproduced while
    testing this, see tests/test_uasr_recovery_persistence.py), because the
    resumed generator tries to close a session this function's caller may
    already be using or have closed itself, sometimes from a different
    asyncio loop. Getting a raw session straight from the session factory
    sidesteps that: there is no wrapping generator to abandon, so the
    caller's own ``await db.close()`` (required once done with it) is the
    only close that ever happens -- see
    ``mapek_worker.MAPEKWorker._persist_and_maybe_cross_heal``, which does
    exactly that. Returns None on any exception (still logged, and the
    session is closed before returning) or when ``return_row`` is False.
    """
    if return_row:
        db = get_session_factory()()
        try:
            drift_event, recovery_rec = _build_rows(batch, drift, recovery)
            db.add(drift_event)
            await db.flush()
            await file_recovery(db, recovery_rec)
            return db, recovery_rec
        except Exception as exc:
            logger.warning(
                "Kafka-path RecoveryRecord persistence skipped for recovery_id=%s: %s",
                recovery.recovery_id, exc,
            )
            await db.close()
            return None

    try:
        async for db in get_session():
            drift_event, recovery_rec = _build_rows(batch, drift, recovery)
            db.add(drift_event)
            await db.flush()
            await file_recovery(db, recovery_rec)
            break
    except Exception as exc:
        logger.warning(
            "Kafka-path RecoveryRecord persistence skipped for recovery_id=%s: %s",
            recovery.recovery_id, exc,
        )
    return None


def _build_rows(
    batch: BatchPayload, drift: DriftDetectionResult, recovery: RecoveryLoopResult,
) -> Tuple[DriftEvent, RecoveryRecord]:
    drift_event = DriftEvent(
        id=recovery.drift_event_id,
        source_id=batch.source_id,
        drift_type=drift.drift_type.value if drift.drift_type else "unknown",
        severity=drift.severity.value if drift.severity else "medium",
        kl_divergence=drift.kl_divergence,
        cosine_distance=drift.cosine_distance,
        drift_vector=drift.drift_vector,
        details={"description": drift.details, "affected_columns": drift.affected_columns},
    )
    recovery_rec = RecoveryRecord(
        id=recovery.recovery_id,
        drift_event_id=recovery.drift_event_id,
        source_id=batch.source_id,
        status=recovery.status.value,
        diagnosis=recovery.diagnosis.hypothesis if recovery.diagnosis else None,
        shim_code=recovery.shim.shim_code if recovery.shim else None,
        generation_method=recovery.shim.generation_method if recovery.shim else "template",
        validation_passed=recovery.shim.validation_passed if recovery.shim else None,
        post_kl_divergence=recovery.shim.post_kl_divergence if recovery.shim else None,
        latency_seconds=recovery.total_latency_seconds,
        completed_at=(
            None if recovery.status == RecoveryStatus.PENDING_APPROVAL
            else datetime.now(timezone.utc)
        ),
    )
    return drift_event, recovery_rec


async def mark_shim_rolled_back(
    source_id: str, shim_code: Optional[str], reason: Optional[str] = None,
) -> Optional[str]:
    """Persist that ``shim_code`` was removed from ``source_id``; returns the record id.

    BUG-266: startup re-deploys every record still marked DEPLOYED, so the record
    that changes status must be the one whose shim was actually removed. The old
    code marked the newest record of ANY status (often a later FAILED or
    PENDING_APPROVAL attempt), leaving the removed shim DEPLOYED -- it came back
    on the next restart -- and the automatic post-heal rollback persisted nothing.

    Picks the newest DEPLOYED record for the source carrying exactly this code,
    falling back to the newest DEPLOYED record when the code is not found.
    """
    # A plain `async with` on the factory, not `async for db in get_session()`: leaving
    # that generator while a read transaction is still open (the nothing-to-mark case)
    # runs its cleanup at garbage collection, where it cannot await.
    async with get_session_factory()() as db:
        rows = (await db.execute(
            select(RecoveryRecord)
            .join(DriftEvent, RecoveryRecord.drift_event_id == DriftEvent.id)
            .where(
                DriftEvent.source_id == source_id,
                RecoveryRecord.status == RecoveryStatus.DEPLOYED.value,
            )
            .order_by(RecoveryRecord.created_at.desc())
        )).scalars().all()
        if not rows:
            return None
        rec = next((r for r in rows if shim_code is not None and r.shim_code == shim_code), rows[0])
        rec.status = RecoveryStatus.ROLLED_BACK.value
        rec.error = reason or rec.error
        await db.commit()
        return rec.id


async def end_standing_shims(loop, batch: BatchPayload, standing: StandingRepairs) -> str:
    """Drop the approved repairs a source no longer needs (BUG-657), from the loop's registry and in the
    database; returns why, in words."""
    source_id = batch.source_id
    for code in standing.ended:
        loop.remove_shim(source_id, code)
    reason = f"Batch {batch.batch_id} was right without this repair and wrong after it: the source no longer needs it."
    for code in standing.ended:
        await mark_shim_rolled_back(source_id, code, reason)
    logger.warning("UASR: %d approved repair(s) of source=%s ended. %s", len(standing.ended), source_id, reason)
    return reason


def standing_shim_filter() -> tuple:
    """The conditions a DEPLOYED record must meet for its shim to run on every batch.

    ADR-002 phase 2a: a standing shim is applied before detection and its output is
    returned as healed, so only a shim a human approved may stand. Before phase 2a,
    AUTO mode deployed the unproven templates (drop a new column, cast a failure to
    None, default a removed column to None, rename by list order, mean-ratio rescale)
    on its own; those records are still DEPLOYED but have no ``decided_by``. They are
    left in the database for an operator to review and are never reloaded.
    """
    return (
        RecoveryRecord.status == RecoveryStatus.DEPLOYED.value,
        RecoveryRecord.shim_code.isnot(None),
        RecoveryRecord.decided_by.isnot(None),
    )


async def load_deployed_shims(source_id: str) -> List[str]:
    """The source's standing (human-approved, DEPLOYED) shim codes in deploy-record order.

    BUG-467: with several UASR replicas the DB is the only registry they share, so a
    replica re-reads this before applying or rolling back a source's shims. Startup
    hydration uses the same ``standing_shim_filter``.
    """
    async with get_session_factory()() as db:
        rows = (await db.execute(
            select(RecoveryRecord.shim_code)
            .join(DriftEvent, RecoveryRecord.drift_event_id == DriftEvent.id)
            .where(DriftEvent.source_id == source_id, *standing_shim_filter())
            .order_by(RecoveryRecord.created_at.asc())
        )).scalars().all()
    return [code for code in rows if code]
