"""
UASR Service — FastAPI microservice for the self-healing layer
================================================================
Runs on port 8009 and exposes:
  - POST /uasr/ingest       — submit a micro-batch for drift detection & recovery
  - POST /uasr/baseline     — register a reference baseline for a source
  - POST /uasr/schema-intent — declare a sanctioned upcoming schema change
  - GET  /uasr/drift/status — list recent drift events (persisted)
  - GET  /uasr/recovery/{id}— details of a recovery attempt (persisted)
  - GET  /uasr/metrics       — Hᵤ & observability dashboard
  - GET  /uasr/metrics/alerts— threshold violation alerts
  - GET  /uasr/correlation   — cross-source drift correlation (report-only heuristic)
  - POST /uasr/gate/check    — semantic gate check for a batch
  - POST /uasr/rollback      — rollback a deployed shim
  - GET  /uasr/shims/{source_id} — list deployed shims
  - GET  /uasr/references/{source_id} — reference embedding versions
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import re
import secrets
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, AsyncGenerator, Dict, Iterable, List, Literal, Optional, Set, Tuple

from fastapi import Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.logging_config import get_logger
from shared.receipt_keys import KeyringError, default_keyring
from shared.service_factory import create_service

from . import repair_proposals
from .cross_source_heal import attempt_cross_source_heal
from .db import get_session, get_session_factory, init_uasr_db
from .drift_detector import DriftDetector
from .mapek_worker import MAPEKConfig, MAPEKWorker, QueueItem, _numeric_column_samples
from .metrics import HealingMetricTracker
from .models import (
    NO_CHANGE,
    BatchPayload,
    DriftDetectionResult,
    DriftEvent,
    DriftType,
    HealingMetric,
    ProvenHealPlan,
    QuarantinedRow,
    RecoveryLoopResult,
    RecoveryMode,
    RecoveryRecord,
    RecoveryStatus,
    RepairDecision,
    RepairProposal,
    StandingRepairs,
    shim_effect,
)
from .receipts import issue_receipt, rows_sha256_async
from .recovery_loop import MEAN_SHIFT_ALERT, RecoveryLoop, RecoveryLoopConfig
from .recovery_persistence import (
    close_answered,
    end_standing_shims,
    file_recovery,
    load_deployed_shims,
    mark_shim_rolled_back,
    standing_shim_filter,
)
from .repair_canary import RepairCanary, RollbackNotPersisted
from .runtime_config import (
    approval_timeout_seconds,
    build_redis_client,
    build_repair_scheduler,
    build_state_store,
    correlation_flags,
    deployment_summary,
    numeric_heal_flags,
    post_heal_validation_batches,
    s18_1_flags,
)
from .semantic_gateway import ReferenceContextMatrix, SemanticGateway
from .tenancy import SEPARATOR, caller_tenant, owned_by, owns_source, scoped_source, source_tenant

logger = get_logger("uasr.service")


# ────────────────────────────────────────────────────────────────────
# Service-level singletons
# ────────────────────────────────────────────────────────────────────
# Declared above the lifespan so the MAPE-K worker can share the same
# detector / recovery_loop / tracker instances the HTTP endpoints use —
# otherwise drift events seen via Kafka wouldn't show up in /uasr/metrics
# and shims deployed via either path wouldn't apply to the other.

# Deployment mode is env-driven (see runtime_config): the same image runs
# single-node (in-memory state, in-process repair scheduling) or as a fleet
# (Redis-shared state, cross-node repair admission) with no code change.
# A cold replica with UASR_STATE_BACKEND=redis serves any source because the
# baselines live in Redis, written by its peers.
_redis_client = None
if (
    os.getenv("UASR_STATE_BACKEND", "memory").lower() == "redis"
    or os.getenv("UASR_REPAIR_BACKEND", "local").lower() in ("distributed", "redis", "fleet")
):
    _redis_client = build_redis_client()

# BUG-467: the shim registry is per process, so in fleet mode an approve or rollback
# on one replica never reached the others. Each replica re-reads a source's DEPLOYED
# shims from the shared DB before it applies, lists or rolls them back.
_SHARED_SHIM_REGISTRY = _redis_client is not None

# Schema-evolution intent (opt-in via UASR_SCHEMA_INTENT_ENABLED): an
# operator/CI migration step can declare an upcoming ALTER TABLE via
# POST /uasr/schema-intent before it lands, so drift_detector adopts the
# declared shape as the new baseline instead of raising drift for it. Off
# by default -- unchanged behaviour for every existing deployment.
_SCHEMA_INTENT_ENABLED = os.getenv("UASR_SCHEMA_INTENT_ENABLED", "false").lower() in (
    "1",
    "true",
    "yes",
)
_SCHEMA_INTENT_DEFAULT_TTL_SECONDS = float(os.getenv("UASR_SCHEMA_INTENT_TTL_SECONDS", "3600"))

_detector = DriftDetector(
    state_store=build_state_store(redis_client=_redis_client),
    schema_intent_enabled=_SCHEMA_INTENT_ENABLED,
)
# Repair-admission backend (local RepairScheduler or DistributedRepairCoordinator);
# started in the lifespan when the MAPE-K worker runs. None => await recoveries
# directly (legacy one-worker-per-process behaviour).
_repair_scheduler = build_repair_scheduler(redis_client=_redis_client)
_matrix = ReferenceContextMatrix()
_gateway = SemanticGateway(matrix=_matrix)
_CORRELATION_WINDOW_SECONDS, _CORRELATION_MIN_SOURCES, _CORRELATION_AUTO_HEAL = correlation_flags()
_tracker = HealingMetricTracker(
    correlation_window_seconds=_CORRELATION_WINDOW_SECONDS,
    correlation_min_sources=_CORRELATION_MIN_SOURCES,
)
# S41: supervised self-healing. UASR_RISK_TIERED=false lets risky shims
# auto-deploy without human approval; DSR-015 (2026-09-10) flipped the
# default to safe (true) since UASR_RECOVERY_MODE=auto|supervised|monitor_only
# sets how aggressive AUTO is, but auto-deploying an unreviewed self-heal
# shim into production is the higher-risk default to ship unconditionally.
_RISK_TIERED = os.getenv("UASR_RISK_TIERED", "true").lower() in ("1", "true", "yes")
try:
    _RECOVERY_MODE = RecoveryMode(os.getenv("UASR_RECOVERY_MODE", "auto").lower())
except ValueError:
    _RECOVERY_MODE = RecoveryMode.AUTO

def _mapek_config() -> MAPEKConfig:
    """Build the worker config from the environment.

    A named seam rather than an inline ``MAPEKConfig()``: the inline version is
    exactly how numeric value-healing stayed unreachable in every deployment --
    the fields defaulted False and no code path outside tests ever set them, so
    nothing failed and nothing healed. This is directly assertable.
    """
    use_numeric_semantics, numeric_auto_heal = numeric_heal_flags()
    use_martingale_detector, use_shim_router, _ = s18_1_flags()
    correlation_window_seconds, _, correlation_auto_heal = correlation_flags()
    return MAPEKConfig(
        use_numeric_semantics=use_numeric_semantics,
        numeric_auto_heal=numeric_auto_heal,
        use_martingale_detector=use_martingale_detector,
        use_shim_router=use_shim_router,
        correlation_window_seconds=correlation_window_seconds,
        correlation_auto_heal=correlation_auto_heal,
    )


_, _, _USE_CAUSAL_RL_EVALUATOR = s18_1_flags()
_POST_HEAL_VALIDATION_BATCHES = post_heal_validation_batches()

_loop = RecoveryLoop(
    detector=_detector,
    config=RecoveryLoopConfig(
        max_iterations=3,
        auto_deploy=True,
        risk_tiered=_RISK_TIERED,
        mode=_RECOVERY_MODE,
        use_causal_rl_evaluator=_USE_CAUSAL_RL_EVALUATOR,
        post_heal_validation_batches=_POST_HEAL_VALIDATION_BATCHES,
    ),
)

# ADR-002 safety net step 2: the canary over the next N batches of every proven
# repair /uasr/heal applies. Hydrated from uasr_repair_watches at startup.
_canary = RepairCanary(_POST_HEAL_VALIDATION_BATCHES)

# Set once the worker is up (the queue at startup, Kafka once its bootstrap below
# succeeds). Held at module scope so the handlers, /uasr/mapek/status and shutdown
# can reach it.
_mapek_worker: Optional[MAPEKWorker] = None
# The retry loop itself, held so shutdown can cancel it if Kafka never came up.
_mapek_bootstrap_task: Optional[Any] = None

_APPROVAL_TIMEOUT_SECONDS = approval_timeout_seconds()
_approval_reaper_task: Optional[Any] = None

_MAPEK_RETRY_INITIAL_SECONDS = float(os.getenv("UASR_MAPEK_RETRY_INITIAL_SECONDS", "5"))
_MAPEK_RETRY_MAX_SECONDS = float(os.getenv("UASR_MAPEK_RETRY_MAX_SECONDS", "60"))


async def _mapek_worker_bootstrap() -> None:
    """Start the Kafka-backed MAPE-K worker, retrying with exponential
    backoff on failure instead of giving up for the process's lifetime.

    A Kafka outage at boot used to be permanent: one failed connection
    attempt set ``_mapek_worker = None`` forever, silently disabling
    Monitor/Analyze/Plan/Execute for every batch that would otherwise have
    arrived over Kafka, for the rest of the container's life -- even once
    the broker became reachable again. That is exactly the class of bug
    backend.md's "graceful connection recovery" rule exists to prevent for
    every other network client (Redis, Postgres, LLM APIs); Kafka had no
    such retry at all. This loop is cancelled cleanly on shutdown via
    ``_mapek_bootstrap_task`` if it is still retrying.
    """
    global _mapek_worker
    delay = _MAPEK_RETRY_INITIAL_SECONDS
    while True:
        try:
            worker = MAPEKWorker(
                _mapek_config(),
                detector=_detector,
                recovery_loop=_loop,
                metrics=_tracker,
                repair_scheduler=_repair_scheduler,
                shared_shim_registry=_SHARED_SHIM_REGISTRY,
            )
            await worker.start()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "MAPE-K worker failed to start (retrying in %.0fs): %s",
                delay, exc,
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, _MAPEK_RETRY_MAX_SECONDS)
            continue
        _mapek_worker = worker
        logger.info(
            "MAPE-K worker started (topic=%s, group=%s)",
            worker._cfg.topic, worker._cfg.group_id,
        )
        return


def _mapek_input() -> str:
    """What feeds the MAPE-K worker: "queue", "kafka" or "none".

    BUG-565: the worker used to default to Kafka at localhost:9092, and the free-tier
    box has no broker, so it retried forever and consumed nothing while
    UASR_MAPEK_ENABLED=true said it was on. ADR-002 decision 3: the input is the
    in-process queue; Kafka only when a broker is actually configured.
    """
    if os.getenv("UASR_MAPEK_ENABLED", "false").lower() != "true":
        return "none"
    return "kafka" if os.getenv("UASR_KAFKA_SERVERS", "").strip() else "queue"


async def _start_mapek() -> None:
    """Start the worker on its input. Called from the lifespan."""
    global _mapek_worker, _mapek_bootstrap_task
    mode = _mapek_input()
    if mode == "queue":
        worker = MAPEKWorker(
            _mapek_config(),
            detector=_detector,
            recovery_loop=_loop,
            metrics=_tracker,
            shared_shim_registry=_SHARED_SHIM_REGISTRY,
        )
        await worker.start_queue()
        _mapek_worker = worker
        logger.info("MAPE-K worker started (input=queue)")
    elif mode == "kafka":
        # Only the Kafka loop plans recoveries itself, so only it needs the
        # repair-admission pump (local RepairScheduler); on the queue the HTTP
        # handler already did.
        if _repair_scheduler is not None and hasattr(_repair_scheduler, "start"):
            await _repair_scheduler.start()
        # Bootstrap in the background with retry: a Kafka outage at startup must not
        # crash the rest of the service, and must not disable healing for the
        # process's lifetime. /uasr/mapek/status reports it as not running until the
        # retry loop lands a working connection.
        _mapek_bootstrap_task = asyncio.create_task(
            _mapek_worker_bootstrap(), name="uasr-mapek-bootstrap",
        )


def _enqueue_for_mapek(
    kind: str, batch: BatchPayload, drift: Optional[DriftDetectionResult], rolled_back: List[Dict[str, Any]],
) -> None:
    """Hand a processed batch to the queue worker; never blocks (BUG-565)."""
    if _mapek_worker is not None and _mapek_worker.input == "queue":
        _mapek_worker.submit(QueueItem(
            kind=kind, source_id=batch.source_id, batch_id=batch.batch_id,
            drift=drift or DriftDetectionResult(source_id=batch.source_id, batch_id=batch.batch_id),
            rolled_back=tuple(rolled_back),
        ))


async def _reap_stale_approvals(timeout_seconds: float) -> int:
    """One reaper tick: escalate every PENDING_APPROVAL older than the timeout.

    Mirrors /uasr/recovery/{id}/reject exactly (same status transition, same
    fields set) because a timed-out approval and a human rejection mean the
    same thing to every downstream reader: this needs a human, urgently, and
    nothing was deployed. decided_by identifies the reaper so a queue UI can
    tell "a human rejected this" from "nobody looked in time" apart.

    Returns the number escalated, so the caller can log a non-zero tick --
    the queue going stale with no one watching is exactly the failure mode
    this exists to surface.
    """
    escalated = 0
    # RecoveryRecord.created_at/decided_at are tz-naive DateTime columns (see
    # the S20.2 lesson in docs/SPRINTS.md: a Postgres tz-naive column rejects
    # a tz-aware parameter outright, and SQLite's string-stored DateTime would
    # silently compare wrong against one). Strip tzinfo on every value that
    # crosses into a query or gets written, same as every other producer of
    # these columns does.
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async for session in get_session():
        cutoff = now - timedelta(seconds=timeout_seconds)
        result = await session.execute(
            select(RecoveryRecord).where(
                RecoveryRecord.status == RecoveryStatus.PENDING_APPROVAL.value,
                RecoveryRecord.created_at < cutoff,
            )
        )
        stale = result.scalars().all()
        for rec in stale:
            age_seconds = (now - rec.created_at).total_seconds()
            rec.status = RecoveryStatus.ESCALATED.value
            rec.decided_by = "uasr-approval-reaper"
            rec.decision_note = f"Auto-escalated: pending {age_seconds:.0f}s (> {timeout_seconds:.0f}s timeout)"
            rec.decided_at = now
            logger.warning(
                "Approval-queue escalation: recovery=%s source=%s pending %.0fs (> %.0fs timeout) -- needs a human",
                rec.id, rec.source_id, age_seconds, timeout_seconds,
            )
        if stale:
            await session.commit()
        escalated = len(stale)
        break
    return escalated


async def _approval_reaper_loop(timeout_seconds: float, poll_seconds: float = 30.0) -> None:
    """Background loop: check for stale PENDING_APPROVAL recoveries every
    ``poll_seconds``. A single failed tick (DB hiccup) must not kill the loop
    -- the next tick tries again -- so exceptions are logged, not raised.
    """
    import asyncio

    while True:
        try:
            await _reap_stale_approvals(timeout_seconds)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Approval-queue reaper tick failed (non-fatal): %s", exc)
        await asyncio.sleep(poll_seconds)


# ────────────────────────────────────────────────────────────────────
# Lifespan — DB init + MAPE-K worker (opt-in)
# ────────────────────────────────────────────────────────────────────

async def _restore_standing_shims() -> None:
    """Restore shims that were live before this process started."""
    #
    # _deployed_shims is process-local, and apply_shims() consults it on every
    # batch the MAPE-K worker handles. Without this, a restart (or a second
    # replica) came up with an empty registry and silently passed drifted rows
    # through untransformed — the self-healing layer stopped healing and said
    # nothing. Only DEPLOYED records are selected, so a shim a human rolled back
    # via /uasr/rollback (which persists status=ROLLED_BACK) stays rolled back.
    # ADR-002 phase 2a: and only human-approved ones (standing_shim_filter) -- a
    # template AUTO mode deployed on its own before phase 2a is not proven and must
    # not keep rewriting the source's rows on every batch.
    try:
        rows = []
        unapproved = 0
        async for session in get_session():
            rows = (await session.execute(
                select(DriftEvent.source_id, RecoveryRecord.shim_code)
                .join(DriftEvent, RecoveryRecord.drift_event_id == DriftEvent.id)
                .where(*standing_shim_filter())
                .order_by(RecoveryRecord.created_at.asc())
            )).all()
            unapproved = len((await session.execute(
                select(RecoveryRecord.id).where(
                    RecoveryRecord.status == RecoveryStatus.DEPLOYED.value,
                    RecoveryRecord.shim_code.isnot(None),
                    RecoveryRecord.decided_by.is_(None),
                )
            )).all())
            break
        if unapproved:
            logger.warning(
                "UASR skipped %d DEPLOYED shim(s) no human approved (ADR-002: unproven "
                "auto-deployed templates are not reloaded; review them in the recovery log)",
                unapproved,
            )
        by_source: Dict[str, List[str]] = {}
        for source_id, shim_code in rows:
            if source_id and shim_code:
                by_source.setdefault(source_id, []).append(shim_code)
        restored = _loop.hydrate_deployed_shims(by_source)
        # Logged unconditionally, including the zero case: "restored 0 shims" is
        # the line that tells an operator healing is genuinely inactive rather
        # than silently broken.
        logger.info(
            "UASR restored %d deployed shim(s) across %d source(s)",
            restored, len(by_source),
        )
    except Exception as exc:  # noqa: BLE001 — never block startup on this
        logger.error(
            "UASR could not restore deployed shims (%s: %s) — healing is "
            "INACTIVE for previously-healed sources until they are redeployed",
            type(exc).__name__, exc,
        )


async def _restore_repair_watches() -> None:
    """Reload the canary's watches, kept repairs and rollbacks (ADR-002 safety net
    step 3). A failure is logged, not fatal, like _restore_standing_shims, but the
    canary fails closed until it loads: /uasr/heal retries the load before every
    batch and answers 503 while it cannot, so a rolled-back repair is never proven
    again just because the startup read failed (review of 2ce9d08)."""
    try:
        await _canary.ensure_hydrated()
    except Exception as exc:
        logger.error(
            "UASR could not reload post-heal canary state (%s: %s); /uasr/heal answers "
            "503 until it loads", type(exc).__name__, exc,
        )


@asynccontextmanager
async def _lifespan(_):
    global _mapek_worker, _mapek_bootstrap_task
    await init_uasr_db()
    logger.info("UASR database tables initialised")
    logger.info("UASR deployment mode: %s", deployment_summary())

    await _restore_standing_shims()
    await _restore_repair_watches()

    # MAPE-K worker is opt-in (UASR_MAPEK_ENABLED); see _mapek_input for its input.
    await _start_mapek()

    global _approval_reaper_task
    if _APPROVAL_TIMEOUT_SECONDS > 0:
        _approval_reaper_task = asyncio.create_task(
            _approval_reaper_loop(_APPROVAL_TIMEOUT_SECONDS),
            name="uasr-approval-reaper",
        )
        logger.info(
            "Approval-queue reaper started (timeout=%ds)", _APPROVAL_TIMEOUT_SECONDS,
        )

    try:
        yield
    finally:
        if _approval_reaper_task is not None:
            _approval_reaper_task.cancel()
            try:
                await _approval_reaper_task
            # CancelledError is a BaseException (since Python 3.8), not an
            # Exception -- `except Exception` here never actually caught it,
            # so cancelling this task on shutdown re-raised out of this
            # finally block instead of being swallowed as the comment
            # intended. Any OTHER error was already logged per-tick inside
            # the loop itself, so it's still safe to drop here.
            except (asyncio.CancelledError, Exception):
                pass
        if _mapek_bootstrap_task is not None and not _mapek_bootstrap_task.done():
            _mapek_bootstrap_task.cancel()
            try:
                await _mapek_bootstrap_task
            except (asyncio.CancelledError, Exception):
                pass  # still retrying, nothing was running
        if _mapek_worker is not None:
            try:
                await _mapek_worker.stop()
                logger.info("MAPE-K worker stopped cleanly")
            except Exception as exc:
                logger.warning("MAPE-K worker shutdown raised: %s", exc)
        if _repair_scheduler is not None and hasattr(_repair_scheduler, "stop"):
            try:
                await _repair_scheduler.stop(drain=True)
                logger.info("Repair scheduler stopped cleanly")
            except Exception as exc:
                logger.warning("Repair scheduler shutdown raised: %s", exc)

# ────────────────────────────────────────────────────────────────────
# FastAPI application
# ────────────────────────────────────────────────────────────────────

async def _redis_health_probe() -> None:
    """Health probe: ping Redis when a redis-backed mode is active.

    Registered only when the deployment actually depends on Redis, so a
    single-node (memory/local) deployment keeps a dependency-free /health.
    Raising propagates to /health as a 503 degraded status -- the operator
    signal that shared state / fleet admission has lost its backend.
    """
    if _redis_client is None:
        return
    import asyncio as _asyncio
    await _asyncio.get_event_loop().run_in_executor(None, _redis_client.ping)


async def _db_health_probe() -> str | None:
    """SELECT 1 against UASR's own DB. Returns None on success.

    Unconditional on purpose. The redis probe below is skipped whenever
    UASR_STATE_BACKEND is `memory` — which is exactly what the deployed
    free-tier profile sets — so without this the checks dict was empty, and
    create_service returns a bare {"status": "healthy"} when it has no probes.
    That made /health incapable of failing on the self-healing service itself:
    uasr.db and uasr.duckdb could be corrupt or unwritable and the container
    still reported green to compose, Caddy and any uptime check.
    """
    try:
        from sqlalchemy import text

        async for session in get_session():
            await session.execute(text("SELECT 1"))
            break
        return None
    except Exception as exc:  # noqa: BLE001 — surface the message to the caller
        return f"db unreachable: {type(exc).__name__}: {exc}"


_uasr_health_checks = {"db": _db_health_probe}
if _redis_client is not None:
    _uasr_health_checks["redis"] = _redis_health_probe

app = create_service(
    name="UASR Service",
    service_tag="uasr_service",
    description="Universal Agentic Semantic Recovery — self-healing data pipeline layer",
    lifespan=_lifespan,
    health_checks=_uasr_health_checks or None,
)


# ────────────────────────────────────────────────────────────────────
# DB dependency
# ────────────────────────────────────────────────────────────────────

async def _sync_shims(source_id: str) -> None:
    if _SHARED_SHIM_REGISTRY:
        _loop.set_deployed_shims(source_id, await load_deployed_shims(source_id))


async def _apply_standing_shims(batch: BatchPayload) -> Tuple[StandingRepairs, List[Dict[str, Any]]]:
    """Run this source's approved repairs on ``batch``, in place, with an alert if they ended here (BUG-657).
    Call under ``_canary.lock``."""
    await _sync_shims(batch.source_id)
    standing = await _loop.apply_standing_shims(batch)
    if not standing.ended:
        return standing, []
    reason = await end_standing_shims(_loop, batch, standing)
    return standing, [{"type": "repair_ended", "severity": "low", "affected_columns": [],
                       "details": f"An approved repair has ended. {reason}"}]


async def _has_approved_repair(batch: BatchPayload) -> bool:
    """Whether the repairs a person approved for this source would make a faulty ``batch`` right."""
    await _sync_shims(batch.source_id)
    if not _loop.get_deployed_shims(batch.source_id):
        return False
    repaired = batch.model_copy(deep=True)
    standing = await _loop.apply_standing_shims(repaired)
    if standing.applied < standing.due or standing.wrong_rows is not None:
        return False
    return await asyncio.to_thread(_loop.fits_baseline, repaired)


async def _sync_canary(source_id: str) -> None:
    """Bring one source's canary state up to date. Call under ``_canary.lock``.

    Fails closed: while the rollbacks this batch must respect cannot be read, the
    batch is not healed at all (503) rather than proven against a partial blocked set."""
    try:
        await _canary.sync(source_id, shared=_SHARED_SHIM_REGISTRY)
    except Exception as exc:
        logger.error("UASR canary state unavailable for %s (%s: %s); refusing to heal",
                     source_id, type(exc).__name__, exc)
        raise _canary_unavailable() from exc


def _canary_unavailable() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail="post-heal canary state is unavailable, so rolled-back repairs cannot "
               "be ruled out; the batch was not healed, retry later",
    )


async def _observe_canary(source_id: str, *args) -> Any:
    """``_canary.observe`` that fails closed: a rollback whose ROLLED_BACK row could not
    be written is not announced as decided, the batch is answered 503 (review of
    2ce9d08: the DB kept 'watching', so a restart or another replica re-applied it)."""
    try:
        return await _canary.observe(source_id, *args)
    except RollbackNotPersisted as exc:
        logger.error("UASR canary rollback for %s not persisted (%s); refusing to answer",
                     source_id, exc)
        raise _canary_unavailable() from exc


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async for session in get_session():
        yield session


# ────────────────────────────────────────────────────────────────────
# Request / Response models
# ────────────────────────────────────────────────────────────────────

# The audit ledger files a source's receipts and decisions under what follows its tenant ("acme::orders"), so there must
# be something: neither blank nor ending in the separator.
SourceId = Annotated[str, Field(pattern=r"([^\s:]|[^:]:)\s*$")]
_HALF_CHARACTER = re.compile("[\ud800-\udfff]")


class UASRRequest(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def _whole_characters(cls, body: Any) -> Any:
        """BUG-731: JSON can hold half of an emoji ("\\ud83d"), as a text has that was cut by its length. UTF-8 cannot,
        and so no answer, receipt or database. One in a column's name used to be accepted from a new source, and then
        every later load of that source failed."""
        rest = [body]
        while rest:
            value = rest.pop()
            if isinstance(value, str):
                if not value.isascii() and (half := _HALF_CHARACTER.search(value)):
                    around = json.dumps(value[max(0, half.start() - 40):half.end()])
                    raise ValueError(f"{around} ends in half of a character, which UTF-8 cannot write. "
                                     "Send the whole character, or leave it out")
            elif isinstance(value, dict):
                rest += value
                rest += value.values()
            elif isinstance(value, list):
                rest += value
        return body


class IngestRequest(UASRRequest):
    source_id: SourceId
    batch_id: str = ""
    columns: List[str] = Field(default_factory=list)
    rows: List[Dict[str, Any]] = Field(default_factory=list)
    schema_snapshot: Optional[Dict[str, Any]] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
    # /uasr/heal only; the other endpoints ignore it. "auto_heal_proven" applies the repairs the
    # batch itself proves (ADR-002). "quarantine_only" changes nothing: a row that a proven repair
    # would have touched is held back as sent, with the repair returned as a proposal.
    mode: Literal["auto_heal_proven", "quarantine_only"] = "auto_heal_proven"


class BaselineRequest(UASRRequest):
    source_id: SourceId
    columns: List[str] = Field(default_factory=list)
    rows: List[Dict[str, Any]] = Field(default_factory=list)
    schema_snapshot: Optional[Dict[str, Any]] = None
    # BUG-563: the connector ingest bridge sends this on every run. Re-registering a
    # source's baseline from today's rows makes today's drift the new normal, so a
    # bridge run only seeds a baseline for a source that has none.
    only_if_absent: bool = False
    # ADR-002 phase 2b: a pipeline's first run registers its baseline from a page of a
    # larger load and declares the whole run here (complete_run, run_rows), so the
    # volume check of later runs compares runs, not pages.
    metadata: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("metadata")
    @classmethod
    def _key_names_columns(cls, metadata: Dict[str, Any], info: ValidationInfo) -> Dict[str, Any]:
        """BUG-731: a key that is ignored switches the duplicate check off that the caller asked for."""
        key = metadata.get("key_columns")
        if key is None:
            return metadata
        if not isinstance(key, list) or not all(isinstance(name, str) for name in key):
            raise ValueError('key_columns must be a list of column names, such as ["order_id"]')
        columns = info.data.get("columns") or list((info.data.get("rows") or [{}])[0])
        if columns and (unknown := [name for name in key if name not in columns]):
            raise ValueError(f"key_columns names what is no column of these rows: {', '.join(unknown)}")
        return metadata


class RollbackRequest(UASRRequest):
    source_id: str


class SchemaIntentRequest(UASRRequest):
    """A sanctioned upcoming schema change, declared before it lands.

    e.g. before a CI migration step runs an ``ALTER TABLE ADD COLUMN`` --
    so the next batch's schema-drift check adopts it as the new baseline
    instead of flagging drift.
    """

    source_id: str
    added_columns: Dict[str, str] = Field(default_factory=dict)
    removed_columns: List[str] = Field(default_factory=list)
    type_changes: Dict[str, str] = Field(default_factory=dict)
    ttl_seconds: Optional[int] = None
    note: Optional[str] = None
    actor: Optional[str] = None


class ApprovalRequest(UASRRequest):
    """S41: a human approving a held recovery out of PENDING_APPROVAL."""
    approver: str
    note: Optional[str] = None


class ProposalApprovalRequest(ApprovalRequest):
    """A person approving a proposed repair. The approval lapses: it vouches that the feed is in this unit and this
    currency, which no batch can check (BUG-622), so the person confirms again after ``expires_in_days``."""
    expires_in_days: int = Field(
        default=repair_proposals.DEFAULT_EXPIRY_DAYS, ge=1, le=repair_proposals.MAX_EXPIRY_DAYS)


class RejectionRequest(UASRRequest):
    """S41: a human rejecting a held recovery (escalates it)."""
    approver: str
    reason: str


class CanaryClearRequest(UASRRequest):
    """An operator lifting a post-heal canary rollback: the repair it names (as
    /uasr/mapek/status lists it) may be proven and watched again for the source."""
    type: str
    column: str
    param: str
    approver: str
    note: Optional[str] = None


class GateCheckRequest(UASRRequest):
    source_id: str
    batch_id: str = ""
    columns: List[str] = Field(default_factory=list)
    rows: List[Dict[str, Any]] = Field(default_factory=list)


# ────────────────────────────────────────────────────────────────────
# Helpers
# ────────────────────────────────────────────────────────────────────

def _serialize_drift_event(ev: DriftEvent) -> Dict[str, Any]:
    return {
        "id": ev.id,
        "source_id": ev.source_id,
        "drift_type": ev.drift_type,
        "severity": ev.severity,
        "kl_divergence": ev.kl_divergence,
        "cosine_distance": ev.cosine_distance,
        "details": ev.details,
        "created_at": ev.created_at.isoformat() if ev.created_at else None,
    }


def _changes_data(shim_code: Optional[str]) -> bool:
    return not (shim_effect(shim_code) or "").startswith(NO_CHANGE)


def _serialize_recovery(rec: RecoveryRecord) -> Dict[str, Any]:
    return {
        "id": rec.id,
        "drift_event_id": rec.drift_event_id,
        "source_id": rec.source_id,
        "status": rec.status,
        "diagnosis": rec.diagnosis,
        "shim_code": rec.shim_code,
        # What a person decides on (BUG-644): null when the code does not say what it does.
        "effect": shim_effect(rec.shim_code),
        "changes_data": _changes_data(rec.shim_code),
        "generation_method": rec.generation_method,
        "validation_passed": rec.validation_passed,
        "post_kl_divergence": rec.post_kl_divergence,
        "latency_seconds": rec.latency_seconds,
        "error": rec.error,
        "decided_by": rec.decided_by,
        "decision_note": rec.decision_note,
        "decided_at": rec.decided_at.isoformat() if rec.decided_at else None,
        "created_at": rec.created_at.isoformat() if rec.created_at else None,
        "completed_at": rec.completed_at.isoformat() if rec.completed_at else None,
    }


# ────────────────────────────────────────────────────────────────────
# Endpoints
# ────────────────────────────────────────────────────────────────────

async def _attempt_cross_source_heal(
    drift_result,
    batch: BatchPayload,
    recovery_rec: RecoveryRecord,
    db: AsyncSession,
):
    """Thin wrapper around the shared ``cross_source_heal.attempt_cross_source_heal``,
    binding it to this module's ``_tracker``/``_loop`` singletons and
    ``_CORRELATION_WINDOW_SECONDS``. Kept as a module-level function (rather
    than inlined at each call site) so existing tests can still patch
    ``uasr.service._tracker``/``uasr.service._loop`` and call this directly —
    the actual borrow-and-revalidate logic lives in ``cross_source_heal.py``,
    shared with the Kafka MAPE-K worker.
    """
    return await attempt_cross_source_heal(
        drift_result, batch, recovery_rec, db, _tracker, _loop, _CORRELATION_WINDOW_SECONDS,
    )


async def _prove_or_propose(drift_result, batch: BatchPayload, db: AsyncSession):
    """ADR-002: apply only proven repairs; anything unproven gets a proposal, not a fix.

    The recovery loop (diagnosis, templates) runs only when some fault could not
    be proven, and what it produces is held for review -- it is never applied. A batch
    the proven rules fully explain needs no proposal, and neither does one whose repair
    is approved already but not applied here: /uasr/ingest returns no rows and
    quarantine_only changes none, so both asked again on every batch (BUG-633). Nor is a guess made for a column
    whose repair is proposed: it stood in the queue in place of the proposal, and once approved it ran on every batch
    without the proof, without an end and without a record in the ledger (BUG-727).
    A repair the canary rolled back for this source is not proven again. A repair no batch can prove
    (a unit change in integer cents, BUG-622) is applied only when a person approved it for this source
    and the baseline it has (``repair_proposals``), and then only if this batch still proves it.
    """
    # First, so an approval the ledger could not take when it was made holds from this batch on, not from the next.
    await repair_proposals.settle(db, RepairDecision.source_id == batch.source_id)
    approvals = await repair_proposals.approvals(db, batch.source_id)
    plan = await _loop.prove_repairs(
        drift_result, batch, _canary.blocked(batch.source_id), *approvals)
    if plan.unproven and not plan.all_proposed and not await _has_approved_repair(batch):
        return plan, await _loop.run(_without_columns(drift_result, {r.column for r in plan.proposals}), batch)
    return plan, RecoveryLoopResult(
        drift_event_id=batch.batch_id,
        recovery_id=uuid.uuid4().hex[:16],
        status=RecoveryStatus.DEPLOYED if plan.repairs and not plan.unproven else RecoveryStatus.DETECTED,
    )


def _without_columns(drift_result: DriftDetectionResult, columns: Set[str]) -> DriftDetectionResult:
    """``drift_result`` as far as it is about other columns than ``columns``."""
    rest = [c for c in drift_result.affected_columns if c not in columns]
    if not columns or drift_result.drift_type != DriftType.STATISTICAL or not rest:
        return drift_result
    return drift_result.model_copy(update={
        "affected_columns": rest, "drift_vector": {**drift_result.drift_vector, "affected_columns": rest}})


def _generation_method(plan: ProvenHealPlan, loop_result) -> str:
    if not plan.unproven:
        return "proven"
    return loop_result.shim.generation_method if loop_result.shim else "template"


def _plan_summary(plan: ProvenHealPlan, proposed: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    return {
        "repairs": [r.model_dump() for r in plan.repairs],
        "proposed_repairs": proposed or [],
        "alerts": plan.alerts,
        "degraded": plan.degraded,
    }


async def _file_proposals(db: AsyncSession, batch: BatchPayload, plan: ProvenHealPlan, recovery_id: str) -> List[Dict[str, Any]]:
    """The repairs this batch supports and did not get, as the ``proposed_repairs`` a response carries. One it could not
    prove is filed, once per source and repair, and comes back with its proposal id, its status (a person may already
    have rejected it) and how many batches have raised it. One that has its approval, and was not applied because
    something else holds the batch, comes back as approved, so nobody goes on waiting for a decision on it."""
    approved = [r.model_dump() for r in plan.proposals if r.proof.get("approval")]
    unproven = [r for r in plan.proposals if not r.proof.get("approval")]
    if not unproven:
        return _approved_as_proposed(approved)
    filed = await repair_proposals.record(
        db, batch.source_id, unproven, rows_held=len(plan.quarantined_rows), batch_id=batch.batch_id,
        recovery_id=recovery_id)
    return _approved_as_proposed(approved) + [repair_proposals.as_repair(p) for p in filed]


def _alert_reason(plan: ProvenHealPlan) -> str:
    """Why a heal with alerts and nothing held is not ``healed``. The alert may be all there is, or come with a repair
    that was applied, and the reason must not say it was not."""
    applied = any(r.type in _VALUE_REPAIRS for r in plan.repairs)
    return ("repairs applied, with a warning: " if applied else "detection-only fault(s), nothing to repair: ") + "; ".join(
        a["details"] for a in plan.alerts)


def _approved_as_proposed(held: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Repairs that were not applied, those with an approval saying whose it would have run under."""
    out = []
    for repair in held:
        approval = (repair.get("proof") or {}).get("approval")
        if approval:
            repair = {**repair, "proposal_id": approval.get("proposal_id"), "status": repair_proposals.APPROVED,
                      "decided_by": approval.get("decided_by"), "decided_at": approval.get("decided_at"),
                      "expires_at": approval.get("expires_at")}
        out.append(repair)
    return out


@app.post("/uasr/ingest")
async def ingest_batch(req: IngestRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """
    Submit a micro-batch for drift detection.
    If drift is detected, the recovery loop runs automatically and
    the event + recovery record are persisted to the database.
    """
    # BUG-263: the id is placed inside the caller's tenant, never trusted as sent.
    req.source_id = scoped_source(caller_tenant(request), req.source_id)
    batch = BatchPayload(
        source_id=req.source_id,
        batch_id=req.batch_id or f"batch_{req.source_id}_{uuid.uuid4().hex[:8]}",
        columns=req.columns or (list(req.rows[0].keys()) if req.rows else []),
        rows=req.rows,
        schema_snapshot=req.schema_snapshot,
        metadata=req.metadata,
    )

    gate_decision = _gateway.check(batch)
    # DriftDetector.detect() may hit a blocking Redis round-trip under the
    # distributed/redis UASR backends (state_store.py); the sole uvicorn
    # worker must not stall on it (backend.md async-safety rule).
    drift_result = await asyncio.to_thread(_detector.detect, batch)

    if not drift_result.drift_detected:
        # A verdict only: /uasr/ingest returns no rows, so it opens or judges no canary.
        _enqueue_for_mapek("ingest", batch, drift_result, [])
        return {
            "status": "clean",
            "drift_detected": False,
            "gate": gate_decision.to_dict(),
            "batch_id": batch.batch_id,
        }

    # Persist drift event
    event_id = uuid.uuid4().hex[:16]
    drift_event = DriftEvent(
        id=event_id,
        source_id=batch.source_id,
        drift_type=drift_result.drift_type.value if drift_result.drift_type else "unknown",
        severity=drift_result.severity.value if drift_result.severity else "medium",
        kl_divergence=drift_result.kl_divergence,
        cosine_distance=drift_result.cosine_distance,
        drift_vector=drift_result.drift_vector,
        details={"description": drift_result.details, "affected_columns": drift_result.affected_columns},
    )
    db.add(drift_event)
    # BUG-347: commit, not flush. A flush opened the write transaction, and on the
    # deployed SQLite DB it held the write lock through the whole recovery loop
    # (LLM calls, sandbox), so every other writer failed with 'database is locked'.
    await db.commit()
    # After the commit: the queue item announces a fault the DB holds (review of bb2bbac).
    _enqueue_for_mapek("ingest", batch, drift_result, [])

    # The same proof /uasr/heal applies, against the same synced blocked set, so the
    # verdict here is the one heal would act on (review of bb2bbac: ingest read the
    # blocked set unsynced, so in shared mode it could differ).
    async with _canary.lock(batch.source_id):
        await _sync_canary(batch.source_id)
        plan, loop_result = await _prove_or_propose(drift_result, batch, db)
        proposed = await _file_proposals(db, batch, plan, loop_result.recovery_id)

    # Persist recovery record
    recovery_rec = RecoveryRecord(
        id=loop_result.recovery_id,
        drift_event_id=event_id,
        source_id=batch.source_id,
        status=loop_result.status.value,
        diagnosis=loop_result.diagnosis.hypothesis if loop_result.diagnosis else None,
        shim_code=loop_result.shim.shim_code if loop_result.shim else None,
        generation_method=_generation_method(plan, loop_result),
        validation_passed=loop_result.shim.validation_passed if loop_result.shim else None,
        post_kl_divergence=loop_result.shim.post_kl_divergence if loop_result.shim else None,
        latency_seconds=loop_result.total_latency_seconds,
        # PENDING_APPROVAL holds stay open (no completed_at) until a human acts.
        completed_at=None if loop_result.status == RecoveryStatus.PENDING_APPROVAL else datetime.now(timezone.utc),
    )
    recovery_id = (await file_recovery(db, recovery_rec)).id  # the one to approve or reject

    # Update in-memory metrics tracker
    _tracker.record_from_loop_result(batch.source_id, loop_result, drift_result)

    # Candidate #5, opt-in: this source's own recovery failed -- try a
    # correlated sibling's already-DEPLOYED shim before giving up.
    cross_healed = False
    if loop_result.status == RecoveryStatus.FAILED and _CORRELATION_AUTO_HEAL:
        healed = await _attempt_cross_source_heal(drift_result, batch, recovery_rec, db)
        if healed is not None:
            loop_result, recovery_id = healed, healed.recovery_id
            cross_healed = True

    return {
        "status": loop_result.status.value,
        "drift_detected": True,
        "drift_type": drift_result.drift_type.value if drift_result.drift_type else None,
        "severity": drift_result.severity.value if drift_result.severity else None,
        "drift_event_id": event_id,
        "recovery_id": recovery_id,
        "shim_deployed": loop_result.shim.deployed if loop_result.shim else False,
        "post_kl": loop_result.shim.post_kl_divergence if loop_result.shim else None,
        "latency_seconds": round(loop_result.total_latency_seconds, 3),
        "gate": gate_decision.to_dict(),
        "cross_source_healed": cross_healed,
        # A verdict, not rows: how many rows /uasr/heal would hold aside for this batch.
        "quarantined_row_count": len(plan.quarantined_rows),
        **_plan_summary(plan, proposed),
    }


def _standing_shim_changed_row_count(
    batch: BatchPayload, standing: StandingRepairs, ended: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """/uasr/heal's answer when the standing shims returned a different number of rows."""
    shim_rows = standing.wrong_rows
    got = len(shim_rows) if isinstance(shim_rows, list) else type(shim_rows).__name__
    reason = (
        f"the deployed shim(s) for this source turned {len(batch.rows)} row(s) into {got}; "
        "a shim must not drop, add or merge rows, so the batch is held aside as sent"
    )
    logger.error("UASR heal: source=%s %s", batch.source_id, reason)
    return {
        "status": "quarantined",
        "healed": False,
        "degraded": True,
        "shims_applied": 0,
        "standing_shims": standing.due,
        "reason": reason,
        "drift_detected": None,
        "rows": [],
        "quarantined_rows": [
            QuarantinedRow(index=i, row=row, reason=reason).model_dump()
            for i, row in enumerate(batch.rows)
        ],
        "repairs": [],
        "alerts": ended,
        "batch_id": batch.batch_id,
    }


@app.post("/uasr/heal")
async def heal_batch(req: IngestRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """Heal a batch and RETURN THE ROWS. The endpoint any pipeline can attach to.

    This is the difference between a monitor and a self-healing layer.
    ``/uasr/ingest`` detects drift, diagnoses it, generates a shim and files a
    recovery record -- but it hands back a verdict and never touches the
    caller's data.
    Closed-loop healing existed in exactly one place: the Kafka MAPE-K worker.
    Any pipeline that could not publish to Kafka -- Airflow, dbt, Spark, an LLM
    pipeline -- got monitoring and nothing more.

    The sequence below is deliberately the same one mapek_worker.py runs
    (apply known shims -> detect -> recover -> re-apply -> emit healed rows), so
    HTTP and Kafka callers get identical semantics rather than two dialects of
    "healed" that drift apart.

    Why return rows instead of exposing the shim: shims are Python. A dbt model
    or a Spark job cannot execute one, but every pipeline on earth can POST JSON
    and read JSON back. Returning data keeps the integration language-agnostic.

    ADR-002 (phase 2a): on the drift path only PROVEN repairs touch the rows --
    a rename, retype or unit fix whose rule the batch itself satisfies, re-proven
    on every batch (``RecoveryLoop.prove_repairs``). A new column is kept. Rows no
    rule covers are never altered: they come back in ``quarantined_rows`` exactly
    as they were sent (after any standing shims, which ``quarantine_only`` does not apply), each with its reason, and a
    batch-level fault no rule can prove quarantines the whole batch. ``rows`` plus
    ``quarantined_rows`` hold every row the caller sent exactly once; ``index`` is a
    quarantined row's position in it. Standing shims are only those a human approved
    (``standing_shim_filter``); one that changes the row count quarantines the whole
    batch as sent. ``repairs`` lists what was applied and the
    evidence (``proof``). ``healed`` is true only when every returned row is clean
    or repaired by a proven rule; ``degraded`` is true when anything was held
    aside or a detection-only fault (null spike, volume, duplicates) was found.
    Whatever the recovery loop proposes for an unproven fault waits for review
    and never reaches these rows.

    ``canary`` reports the post-heal canary (ADR-002 safety net step 2,
    ``repair_canary``): the watches this batch opened for repairs new to the
    source, kept after N clean batches, or rolled back. A rolled-back repair is
    never applied to this source again; a batch it would fix is quarantined.
    """
    # BUG-263: the id is placed inside the caller's tenant, never trusted as sent.
    # The receipt names the source as the caller knows it and fingerprints the rows exactly as
    # sent, before the tenant namespace and any standing shim touch either.
    own_source_id = req.source_id
    sent_count = len(req.rows)
    sent_sha256 = await rows_sha256_async(req.rows)
    req.source_id = scoped_source(caller_tenant(request), req.source_id)
    batch = BatchPayload(
        source_id=req.source_id,
        batch_id=req.batch_id or _page_id(req),
        columns=req.columns or (list(req.rows[0].keys()) if req.rows else []),
        rows=req.rows,
        schema_snapshot=req.schema_snapshot,
        metadata=req.metadata,
    )
    # ADR-002 canary: one heal per source at a time, from reading its watches to
    # persisting what this batch did to them, so a concurrent heal for the same
    # source can never act on a watch this one has changed (review of 9180b5b,
    # finding 1). Other sources are not serialised.
    async with _canary.lock(batch.source_id):
        out, drift_result = await _heal_locked(batch, db, req.mode)
        # ADR-002 keyed duplicates (PR #806 review 4): the rows this page delivers join
        # its run's key memory, under the same lock as the next page's check.
        await asyncio.to_thread(_detector.record_delivered_keys, batch, out.get("rows") or [])
    out["mode"] = req.mode
    out["batch_id"] = batch.batch_id  # every response names its batch, so a receipt can be bound to it
    await _attach_receipt(out, tenant=caller_tenant(request), source_id=own_source_id,
                          batch_id=batch.batch_id, mode=req.mode, sent_count=sent_count, sent_sha256=sent_sha256)
    _enqueue_for_mapek("heal", batch, drift_result, out.get("canary", {}).get("rolled_back", []))
    return out


async def _attach_receipt(out: Dict[str, Any], *, tenant: Optional[str], source_id: str, batch_id: str,
                          mode: str, sent_count: int, sent_sha256: str) -> None:
    """Sign what this heal did and chain it into the tenant's audit ledger.

    The rows are the caller's whatever happens here, so a receipt that cannot be issued is reported
    as ``receipt: null`` with ``receipt_error`` -- never as a failed heal and never as a signature
    the service could not back.

    ``receipt_salt`` is drawn per heal and returned beside the receipt, not in it: it salts the digests of the
    texts a receipt must not carry (``receipts.claims_of``)."""
    out["receipt_salt"] = secrets.token_hex(16)
    try:
        out["receipt"] = await issue_receipt(
            tenant_id=tenant or "unscoped", source_id=source_id, batch_id=batch_id, mode=mode,
            sent_count=sent_count, sent_sha256=sent_sha256, response=out)
    except asyncio.TimeoutError:
        logger.error("the audit ledger did not answer in time: no receipt for batch %s of source %s",
                     batch_id, source_id)
        out.pop("receipt_salt", None)
        out["receipt"] = None
        out["receipt_error"] = "the audit ledger did not answer in time, so no receipt was issued"
    except KeyringError:
        logger.exception("the receipt keyring is unreadable: no receipt for batch %s of source %s", batch_id, source_id)
        out.pop("receipt_salt", None)
        out["receipt"] = None
        out["receipt_error"] = "the receipt signing keyring is unreadable, so no receipt was issued"
    except Exception:
        logger.exception("could not issue the receipt for batch %s of source %s", batch_id, source_id)
        out.pop("receipt_salt", None)
        out["receipt"] = None
        out["receipt_error"] = "the receipt could not be issued; see the service log"


_VALUE_REPAIRS = ("rename", "retype", "rescale")


def _repair_text(repair: Any) -> str:
    proof = repair.proof or {}
    if repair.type == "rename":
        return f"the vendor's column '{proof.get('from')}' matches '{repair.column}' ({proof.get('rule')}): rename proposed"
    if repair.type == "retype":
        return (f"column '{repair.column}' arrived as {proof.get('from')} but is {proof.get('to')} in the baseline: "
                "a lossless cast is proposed")
    return f"column '{repair.column}' changed units by a factor of {proof.get('factor')}: restoring it is proposed"


def _hold_proven_repairs(plan: ProvenHealPlan, rows: List[Dict[str, Any]]) -> Tuple[ProvenHealPlan, List[Dict[str, Any]]]:
    """``quarantine_only``: the proven repairs become proposals and no value changes.

    A rename, retype or unit repair touches every row of the batch, so every row that was not
    already held for its own reason is held now, exactly as sent, with the repair that would have
    touched it. Rows the plan had already quarantined keep their own reasons. Returns the new plan and
    the proposals (what ``repairs`` would have said)."""
    changing = [r for r in plan.repairs if r.type in _VALUE_REPAIRS]
    if not changing:
        return plan, []
    reason = "held as sent, not changed (quarantine_only): " + "; ".join(_repair_text(r) for r in changing)
    already = {q.index for q in plan.quarantined_rows}
    held = sorted([*plan.quarantined_rows,
                   *(QuarantinedRow(index=i, row=row, reason=reason) for i, row in enumerate(rows) if i not in already)],
                  key=lambda q: q.index)
    kept = [r for r in plan.repairs if r.type not in _VALUE_REPAIRS]
    # That warning is about a repair an approval applied, and here none was (its proof carries the same number).
    alerts = [a for a in plan.alerts if a["type"] != MEAN_SHIFT_ALERT]
    return (plan.model_copy(update={"rows": [], "quarantined_rows": held, "repairs": kept, "alerts": alerts}),
            [r.model_dump() for r in changing])


def _page_id(req: IngestRequest) -> str:
    """A batch id for a caller that sent none. A page of a run (``metadata.run_id``) gets
    one derived from the run id and its content, so a retried page is the same page and
    never its own duplicate in the run's key memory (PR #806 review 4: a retry without a
    batch id flagged all 300 keys). Anything else gets a fresh id, as before."""
    run_id = (req.metadata or {}).get("run_id")
    if run_id is None:
        return f"heal_{req.source_id}_{uuid.uuid4().hex[:8]}"
    content = json.dumps([str(run_id), req.columns, req.rows], sort_keys=True, default=str,
                         separators=(",", ":"))
    return f"heal_{req.source_id}_{hashlib.sha256(content.encode('utf-8')).hexdigest()[:16]}"


async def _heal_locked(
    batch: BatchPayload, db: AsyncSession, mode: str = "auto_heal_proven",
) -> Tuple[Dict[str, Any], Optional[DriftDetectionResult]]:
    await _sync_canary(batch.source_id)
    # 1. Apply shims already deployed for this source, so drift that was
    #    resolved earlier does not re-fire on every batch.
    # quarantine_only changes no value, so a shim an operator approved earlier is not applied to this
    # batch either: its rows come back as sent, and the drift that shim answers is quarantined again.
    standing, ended = (
        (StandingRepairs(), []) if mode == "quarantine_only" else await _apply_standing_shims(batch))
    if standing.wrong_rows is not None:
        # ADR-002: rows + quarantined_rows account for every row the caller SENT.
        # A standing shim that dropped, added or merged rows breaks that, and no
        # index into its output can name the caller's row, so the whole batch is
        # held aside exactly as sent.
        return _standing_shim_changed_row_count(batch, standing, ended), None
    # BUG-271: a standing shim that raised used to be invisible here.
    standing_failed = standing.applied < standing.due

    gate_decision = _gateway.check(batch)
    # See ingest_batch's identical comment: offload the potentially
    # Redis-blocking detect() call off the single uvicorn worker.
    drift_result = await asyncio.to_thread(_detector.detect, batch)
    # BUG-575: rows the detector passes are returned as healed, so they get the
    # sandbox's rank test too; a column it finds moved becomes a statistical finding
    # that the proven repairs must explain, or the batch is quarantined (ADR-002).
    shifted = await asyncio.to_thread(_loop.unexplained_shift, drift_result, batch)
    if shifted is not None:
        drift_result = shifted

    standing_reason = "a deployed shim failed to apply; rows may be only partly transformed"
    if not drift_result.drift_detected:
        # A batch with no drift is a clean batch for every watched repair.
        outcome = await _observe_canary(batch.source_id, None, None, [])
        # ADR-002 phase 2a: clean rows are healed rows -- a pipeline that writes only
        # healed batches must not stall on a clean one just because nothing needed fixing.
        return {
            "status": "clean",
            "healed": not standing_failed,
            "degraded": standing_failed,
            "shims_applied": standing.applied,
            "reason": standing_reason if standing_failed else None,
            "drift_detected": False,
            "rows": batch.rows,
            "quarantined_rows": [],
            "repairs": [],
            "alerts": ended,
            "canary": outcome.to_dict(),
            "batch_id": batch.batch_id,
            "gate": gate_decision.to_dict(),
        }, drift_result

    # 2. New drift: persist the event, then repair what is proven.
    event_id = uuid.uuid4().hex[:16]
    db.add(DriftEvent(
        id=event_id,
        source_id=batch.source_id,
        drift_type=drift_result.drift_type.value if drift_result.drift_type else "unknown",
        severity=drift_result.severity.value if drift_result.severity else "medium",
        kl_divergence=drift_result.kl_divergence,
        cosine_distance=drift_result.cosine_distance,
        drift_vector=drift_result.drift_vector,
        details={
            "description": drift_result.details,
            "affected_columns": drift_result.affected_columns,
        },
    ))
    await db.commit()  # BUG-347: see ingest_batch

    rows_as_sent = copy.deepcopy(batch.rows) if mode == "quarantine_only" else []
    plan, loop_result = await _prove_or_propose(drift_result, batch, db)
    proposed: List[Dict[str, Any]] = []
    if mode == "quarantine_only":
        plan, proposed = _hold_proven_repairs(plan, rows_as_sent)
        proposed = _approved_as_proposed(proposed)
        if proposed and loop_result.status == RecoveryStatus.DEPLOYED:
            # Nothing was deployed: the repairs are only proposed.
            loop_result = loop_result.model_copy(update={"status": RecoveryStatus.DETECTED})
    # The repairs no batch can prove, in either mode: filed once per source, for a person to decide on.
    proposed = proposed + await _file_proposals(db, batch, plan, loop_result.recovery_id)
    # The canary judges its watches on this batch's evidence, then watches the
    # repairs it applied that are new to the source. A repair it rolls back here is
    # never in plan.repairs: a regression means the repair's column failed (so the
    # plan quarantined the batch) or the repair was not proven on it.
    outcome = await _observe_canary(
        batch.source_id, plan.canary_evidence, loop_result.recovery_id, plan.repairs)

    recovery_rec = RecoveryRecord(
        id=loop_result.recovery_id,
        drift_event_id=event_id,
        source_id=batch.source_id,
        status=loop_result.status.value,
        diagnosis=loop_result.diagnosis.hypothesis if loop_result.diagnosis else None,
        shim_code=loop_result.shim.shim_code if loop_result.shim else None,
        generation_method=_generation_method(plan, loop_result),
        validation_passed=loop_result.shim.validation_passed if loop_result.shim else None,
        post_kl_divergence=loop_result.shim.post_kl_divergence if loop_result.shim else None,
        latency_seconds=loop_result.total_latency_seconds,
        completed_at=None if loop_result.status == RecoveryStatus.PENDING_APPROVAL
        else datetime.now(timezone.utc),
    )
    recovery_id = (await file_recovery(db, recovery_rec)).id  # the one to approve or reject
    _tracker.record_from_loop_result(batch.source_id, loop_result, drift_result)

    # Candidate #5, opt-in: this source's own recovery failed -- try a
    # correlated sibling's already-DEPLOYED shim before giving up.
    cross_healed = False
    if loop_result.status == RecoveryStatus.FAILED and _CORRELATION_AUTO_HEAL:
        healed = await _attempt_cross_source_heal(drift_result, batch, recovery_rec, db)
        if healed is not None:
            loop_result, recovery_id = healed, healed.recovery_id
            cross_healed = True

    # 3. Only the proven plan touches the caller's data. A shim the recovery loop
    #    proposed is held for review (ADR-002) and is not applied here.
    # BUG-271: a standing shim that raised leaves the rows only partly transformed,
    # so nothing built on them is healed.
    healed = plan.healed and not standing_failed
    return {
        "status": loop_result.status.value,
        "healed": healed,
        "degraded": plan.degraded or standing_failed,
        "shims_applied": standing.applied,
        "standing_shims": standing.due,
        "drift_detected": True,
        "drift_type": drift_result.drift_type.value if drift_result.drift_type else None,
        "severity": drift_result.severity.value if drift_result.severity else None,
        "drift_event_id": event_id,
        "recovery_id": recovery_id,
        "shim_deployed": False,
        "post_kl": loop_result.shim.post_kl_divergence if loop_result.shim else None,
        "reason": (
            None if healed
            else standing_reason if standing_failed
            else "; ".join(plan.unproven) if plan.unproven
            else _alert_reason(plan) if plan.alerts
            else "quarantine_only: the proven repairs are proposed, none was applied (see proposed_repairs)"
            if proposed
            else "every row was quarantined"
        ),
        "rows": plan.rows,
        "quarantined_rows": [q.model_dump() for q in plan.quarantined_rows],
        "proposed_repairs": proposed,
        "latency_seconds": round(loop_result.total_latency_seconds, 3),
        "gate": gate_decision.to_dict(),
        "cross_source_healed": cross_healed,
        "repairs": [r.model_dump() for r in plan.repairs],
        "alerts": ended + plan.alerts,
        "canary": outcome.to_dict(),
    }, drift_result


@app.post("/uasr/baseline")
async def register_baseline(req: BaselineRequest, request: Request):
    """Register a reference baseline for a data source. A repair somebody approved for the source was approved against
    the baseline it had, so an approval ends with it; ``approvals_ended`` says how many did."""
    req.source_id = scoped_source(caller_tenant(request), req.source_id)
    batch = BatchPayload(
        source_id=req.source_id,
        batch_id=f"baseline_{req.source_id}",
        columns=req.columns or (list(req.rows[0].keys()) if req.rows else []),
        rows=req.rows,
        schema_snapshot=req.schema_snapshot,
        metadata=req.metadata,
    )

    # BUG-563: with only_if_absent an existing baseline is kept, so the rows of this
    # run are compared against it instead of replacing it. A source with only an
    # adopted schema (its first batch was ingested without a baseline) gets its
    # distributions registered but keeps that schema, which a rename since then
    # must still be detected against.
    existing_schema = None
    if req.only_if_absent:
        if await asyncio.to_thread(_detector.has_baseline, batch.source_id):
            return {
                "status": "exists",
                "source_id": req.source_id,
                "row_count": 0,
                "columns": batch.columns,
            }
        existing_schema = await asyncio.to_thread(_detector.schema_baseline, batch.source_id)

    async with get_session_factory()() as db:
        approved = (await repair_proposals.approvals(db, batch.source_id)).in_force
    columns = {column for _, column, _ in approved}
    before = await _baseline_names(batch.source_id, columns)
    # register_baseline() may hit a blocking Redis round-trip under the
    # distributed/redis UASR backends -- offload it (backend.md).
    await asyncio.to_thread(_detector.register_baseline, batch.source_id, batch, existing_schema)
    after = await _baseline_names(batch.source_id, columns)
    version_id = _gateway.register_baseline(batch, desc="manual-baseline")

    # DSR-009: this manual one-shot path is the other place a baseline can
    # be registered outside the Kafka/mapek_worker batch loop (which now
    # re-baselines the martingale channel itself in _knowledge_update).
    # Without this, an operator calling /uasr/baseline before any batch has
    # flowed through Kafka would leave the martingale channel permanently
    # un-baselined even with use_martingale_detector=True.
    if _mapek_worker is not None and _mapek_worker._martingale is not None:
        samples = _numeric_column_samples(batch)
        if samples:
            # Offloaded like _detector.register_baseline above -- rebuilding
            # every column's ConformalDriftMartingale can be nontrivial CPU
            # work on the single uvicorn worker.
            await asyncio.to_thread(
                _mapek_worker._martingale.register_baseline, batch.source_id, samples
            )

    return {
        "status": "registered",
        "source_id": req.source_id,
        "reference_version": version_id,
        "row_count": len(req.rows),
        "columns": batch.columns,
        # Nothing is written for them: an approval names the baseline it was given for.
        "approvals_ended": sum(a["baseline"] == before[column] != after[column] for (_, column, _), a in approved.items()),
    }


async def _baseline_names(source_id: str, columns: Iterable[str]) -> Dict[str, Optional[str]]:
    """The name of the baseline each of ``columns`` has now (``ColumnDistribution.identity``), None for one without.
    Off the event loop: the state store may be Redis (backend.md)."""
    if not columns:
        return {}
    baseline = await asyncio.to_thread(_detector.baseline_distributions, source_id)
    return {column: dist.identity() if (dist := baseline.get(column)) else None for column in columns}


@app.post("/uasr/schema-intent")
async def declare_schema_intent(req: SchemaIntentRequest, request: Request):
    """Declare a sanctioned upcoming schema change for a source.

    Gated on UASR_SCHEMA_INTENT_ENABLED -- fails closed (400) like the
    other opt-in MAPE-K flags (UASR_MAPEK_ENABLED, UASR_RISK_TIERED)
    rather than silently no-oping, so a caller can't believe an intent was
    recorded when the detector will never consult it.

    KNOWN GAP (matches the pre-existing lack of tenant scoping on
    /uasr/baseline and /uasr/rollback, same file): ``source_id`` is not
    checked against the caller's tenant, so any bearer-authenticated caller
    can declare an intent for a source they don't own. Unlike a stray
    baseline override, this actively suppresses drift alerting for up to
    ``ttl_seconds`` and so can mask a genuine incident. Left as-is pending
    an explicit go/no-go on perimeter auth being sufficient -- do not add
    ad hoc tenant checks here without doing the same for the other two
    endpoints, which would just fragment the (still missing) scoping model.
    """
    if not _SCHEMA_INTENT_ENABLED:
        raise HTTPException(
            status_code=400,
            detail="UASR_SCHEMA_INTENT_ENABLED is not set; schema intent is disabled",
        )
    req.source_id = scoped_source(caller_tenant(request), req.source_id)

    ttl_seconds = (
        req.ttl_seconds if req.ttl_seconds is not None else _SCHEMA_INTENT_DEFAULT_TTL_SECONDS
    )
    # declare_schema_intent() may hit a blocking Redis round-trip under the
    # distributed/redis UASR backends -- offload it (backend.md).
    await asyncio.to_thread(
        _detector.declare_schema_intent,
        req.source_id,
        added=req.added_columns,
        removed=req.removed_columns,
        type_changes=req.type_changes,
        ttl_seconds=ttl_seconds,
        note=req.note,
        actor=req.actor,
    )
    return {
        "status": "declared",
        "source_id": req.source_id,
        "expires_in_seconds": ttl_seconds,
    }


# Upper bound for caller-supplied `limit` on the list endpoints (BUG-274).
_MAX_LIST_LIMIT = 500


@app.get("/uasr/drift/status")
async def drift_status(
    request: Request,
    source_id: Optional[str] = None,
    limit: Annotated[int, Query(ge=1, le=_MAX_LIST_LIMIT)] = 50,
    db: AsyncSession = Depends(get_db),
):
    """List recent drift events from the persistent database."""
    tenant = caller_tenant(request)
    stmt = select(DriftEvent).order_by(DriftEvent.created_at.desc()).limit(limit)
    owned = _owned(request, DriftEvent.source_id)
    if owned is not None:
        stmt = stmt.where(owned)
    if source_id:
        stmt = stmt.where(DriftEvent.source_id == scoped_source(tenant, source_id))
    result = await db.execute(stmt)
    events = result.scalars().all()

    # Also include in-memory state for sources without DB events yet
    in_memory = []
    baselines = await asyncio.to_thread(lambda: _detector._baselines)
    for sid in baselines.keys():
        if not owns_source(tenant, sid):
            continue
        if not any(e.source_id == sid for e in events):
            in_memory.append({
                "source_id": sid,
                "has_baseline": True,
                "has_reference_embedding": _gateway.matrix.active_embedding(sid) is not None,
                "deployed_shims": len(_loop.get_deployed_shims(sid)),
                "from_memory": True,
            })

    return {
        "events": [_serialize_drift_event(e) for e in events],
        "in_memory_sources": in_memory,
        "total": len(events),
    }


# ── S41: human-in-the-loop approval queue ────────────────────────────
# Declared BEFORE /uasr/recovery/{recovery_id}: FastAPI matches routes in
# declaration order, so with the parameterised route first this literal path
# never ran — "pending" was captured as a recovery id and the endpoint
# answered 404 "Recovery record 'pending' not found". The whole supervised
# self-healing approval queue was unreachable for that reason alone.
@app.get("/uasr/recovery/pending")
async def pending_approvals(
    request: Request, limit: Annotated[int, Query(ge=1, le=_MAX_LIST_LIMIT)] = 50, db: AsyncSession = Depends(get_db),
):
    """List recoveries held in PENDING_APPROVAL, awaiting a human decision."""
    stmt = select(RecoveryRecord).where(RecoveryRecord.status == RecoveryStatus.PENDING_APPROVAL.value)
    owned = _owned(request, RecoveryRecord.source_id)
    if owned is not None:
        stmt = stmt.where(owned)
    result = await db.execute(stmt.order_by(RecoveryRecord.created_at.desc()).limit(limit))
    records = result.scalars().all()
    return {"pending": [_serialize_recovery(r) for r in records], "count": len(records)}


@app.get("/uasr/recovery/{recovery_id}")
async def recovery_detail(recovery_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    """Get details of a specific recovery attempt from the database."""
    result = await db.execute(
        select(RecoveryRecord).where(RecoveryRecord.id == recovery_id)
    )
    rec = result.scalar_one_or_none()
    # Another tenant's record answers exactly like a missing one.
    if rec is None or not _visible(request, rec.source_id):
        raise HTTPException(status_code=404, detail=f"Recovery record '{recovery_id}' not found")
    return {"recovery": _serialize_recovery(rec)}


@app.get("/uasr/drift/{drift_event_id}/recovery")
async def list_recoveries_for_event(
    drift_event_id: str, request: Request, limit: Annotated[int, Query(ge=1, le=_MAX_LIST_LIMIT)] = 100, db: AsyncSession = Depends(get_db),
):
    """List all recovery attempts for a specific drift event."""
    stmt = select(RecoveryRecord).where(RecoveryRecord.drift_event_id == drift_event_id)
    owned = _owned(request, RecoveryRecord.source_id)
    if owned is not None:
        stmt = stmt.where(owned)
    result = await db.execute(stmt.order_by(RecoveryRecord.created_at.desc()).limit(limit))
    records = result.scalars().all()
    return {"recoveries": [_serialize_recovery(r) for r in records], "count": len(records)}


def _owned(request: Request, column: Any) -> Any:
    """SQL condition limiting ``column`` (a source_id) to the caller's tenant, or None
    when the request carries no identity (see uasr/tenancy.py)."""
    tenant = caller_tenant(request)
    if tenant is None:
        return None
    own = owned_by(tenant, column)
    if _is_admin(request):
        return or_(own, ~column.contains(SEPARATOR, autoescape=True))
    return own


def _is_admin(request: Request) -> bool:
    user = getattr(request.state, "user", None)
    return isinstance(user, dict) and user.get("role") == "admin"


def _visible(request: Request, source_id: Optional[str]) -> bool:
    """Whether the caller may see or decide on a recovery for ``source_id``.

    BUG-349: the shared Kafka MAPE-K worker files its recoveries under an
    un-namespaced source id (no tenant owns it), so once auth was on nobody --
    admins included -- could list, approve, reject or inspect them. Admins, who
    already run that worker (_require_admin), now own those platform sources."""
    return owns_source(caller_tenant(request), source_id) or (
        _is_admin(request) and source_tenant(source_id) is None)


def _require_admin(request: Request) -> None:
    """Platform-wide operations (the shared Kafka worker) need the admin role once
    the request is authenticated; an unauthenticated one is local development."""
    user = getattr(request.state, "user", None)
    if isinstance(user, dict) and user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="This operation requires the admin role")


def _decision_maker(request: Request, claimed: str) -> str:
    """Who is recorded as having made an approve/reject decision.

    BUG-262: this came straight from the request body, so any caller could sign a
    decision as someone else and the audit trail would say so. The authenticated
    principal wins; the body value is used only when the request carries none
    (auth disabled: local development)."""
    user = getattr(request.state, "user", None)
    if isinstance(user, dict):
        identity = user.get("email") or user.get("sub")
        if identity:
            return str(identity)
    return claimed


async def _claim_pending_recovery(
    db: AsyncSession, recovery_id: str, values: Dict[str, Any], request: Request,
) -> RecoveryRecord:
    """Move a recovery out of PENDING_APPROVAL exactly once, or raise 404 / 409.

    BUG-272: approve and reject read the row, checked its status and wrote it back
    across awaits, so two concurrent approvals (or an approval racing the stale-
    approval reaper) both passed the check and the shim was deployed twice. The
    status test is now part of the UPDATE itself, so only one caller can win. What
    the decision answers too leaves the queue in the same commit, and a refusal
    commits nothing."""
    claim = update(RecoveryRecord).where(
        RecoveryRecord.id == recovery_id,
        RecoveryRecord.status == RecoveryStatus.PENDING_APPROVAL.value,
    )
    # Only the tenant that owns the source may decide on its recovery (BUG-262);
    # the condition is part of the UPDATE, so another tenant's call changes nothing.
    owned = _owned(request, RecoveryRecord.source_id)
    if owned is not None:
        claim = claim.where(owned)
    claimed = await db.execute(claim.values(**values))
    rec = (await db.execute(
        select(RecoveryRecord).where(RecoveryRecord.id == recovery_id)
    )).scalar_one_or_none()
    refusal = None
    if rec is None or not _visible(request, rec.source_id):
        refusal = HTTPException(status_code=404, detail=f"Recovery '{recovery_id}' not found")
    elif claimed.rowcount != 1:
        refusal = HTTPException(
            status_code=409,
            detail=f"Recovery '{recovery_id}' is '{rec.status}', not pending approval",
        )
    elif rec.status == RecoveryStatus.DEPLOYED.value and not _changes_data(rec.shim_code):
        refusal = HTTPException(status_code=409, detail=f"There is no repair to approve. {shim_effect(rec.shim_code)}")
    if refusal is not None:
        await db.rollback()
        raise refusal
    await close_answered(db, rec)
    await db.commit()
    return rec


@app.post("/uasr/recovery/{recovery_id}/approve")
async def approve_recovery(
    recovery_id: str, req: ApprovalRequest, request: Request, db: AsyncSession = Depends(get_db),
):
    """Approve a held recovery: deploy its shim and record the decision."""
    now = datetime.now(timezone.utc)
    rec = await _claim_pending_recovery(db, recovery_id, {
        "status": RecoveryStatus.DEPLOYED.value,
        "decided_by": _decision_maker(request, req.approver),
        "decision_note": req.note,
        "decided_at": now,
        "completed_at": now,
    }, request)

    # Deploy the human-approved shim back to its source (fail-closed until now).
    # After the claim: the row is already DEPLOYED, so a crash here is repaired by
    # startup hydration, and a second caller can never reach this line.
    if rec.source_id and rec.shim_code:
        _loop.deploy_approved_shim(rec.source_id, rec.shim_code, recovery_id)
    return {"status": "approved", "recovery": _serialize_recovery(rec)}


@app.post("/uasr/recovery/{recovery_id}/reject")
async def reject_recovery(
    recovery_id: str, req: RejectionRequest, request: Request, db: AsyncSession = Depends(get_db),
):
    """Reject a held recovery: escalate it for human intervention, no deploy."""
    rec = await _claim_pending_recovery(db, recovery_id, {
        "status": RecoveryStatus.ESCALATED.value,
        "decided_by": _decision_maker(request, req.approver),
        "decision_note": req.reason,
        "decided_at": datetime.now(timezone.utc),
    }, request)
    return {"status": "escalated", "recovery": _serialize_recovery(rec)}


# ── ADR-002 phase 2c: repairs a person decides on ───────────────────────────────────────
# A repair no batch can prove (a unit change in integer cents, BUG-622) is held and proposed; the proposal is filed once
# per source (``repair_proposals``). Approving it authorizes that repair for that source and the baseline it has: every
# heal still proves it on its own batch, the canary watches it, and a revoke ends it. Routes are declared literal first
# (backend.md).

_LIST_PAGE = 200

@app.get("/uasr/proposals")
async def list_proposals(
    request: Request, status: str = "pending", source_id: Optional[str] = None,
    limit: Annotated[int, Query(ge=1, le=_MAX_LIST_LIMIT)] = 50, db: AsyncSession = Depends(get_db),
):
    """The repairs a batch supported but could not prove, filed once per source, newest first."""
    if status != "all" and status not in repair_proposals.STATUSES:
        raise HTTPException(
            status_code=422, detail=f"status must be one of {', '.join(repair_proposals.STATUSES)}, or all")
    owned = _owned(request, RepairProposal.source_id)
    scope = [] if owned is None else [owned]
    if source_id:
        names = {scoped_source(caller_tenant(request), source_id)}
        if _is_admin(request):  # who also decides on the sources no tenant owns, whose ids have no prefix to add
            names.add(source_id)
        scope.append(RepairProposal.source_id.in_(names))
    await repair_proposals.settle(db, *scope)
    # The order is read once, because a proposal that a batch raises in the meantime moves to the front. A status is
    # derived (``repair_proposals.status_of``), so it is filtered here and not in the query.
    ids = (await db.execute(select(RepairProposal.id).where(*scope).order_by(
        RepairProposal.last_seen_at.desc(), RepairProposal.id))).scalars().all()
    found: List[Dict[str, Any]] = []
    for start in range(0, len(ids), _LIST_PAGE):
        at = {id_: i for i, id_ in enumerate(ids[start:start + _LIST_PAGE])}
        page = sorted((await db.execute(select(RepairProposal).where(RepairProposal.id.in_(at)))).scalars(),
                      key=lambda p: at[p.id])
        by_source: Dict[str, List[RepairProposal]] = {}
        for p in page:
            by_source.setdefault(p.source_id, []).append(p)
        names_of = {source: await _baseline_names(source, {p.column_name for p in proposals if p.decisions})
                    for source, proposals in by_source.items()}
        entries = [repair_proposals.serialize(p, names_of[p.source_id].get(p.column_name)) for p in page]
        found += [entry for entry in entries if status in ("all", entry["status"])]
        if len(found) >= limit:
            break
    return {"proposals": found[:limit], "count": len(found[:limit])}


async def _own_proposal(db: AsyncSession, request: Request, proposal_id: str) -> RepairProposal:
    """The proposal, or 404: another tenant's answers exactly like a missing one (BUG-262)."""
    found = await repair_proposals.get(db, proposal_id)
    if found is None or not _visible(request, found.source_id):
        raise HTTPException(status_code=404, detail=f"Proposal '{proposal_id}' not found")
    return found


async def _decide_proposal(
    db: AsyncSession, request: Request, proposal_id: str, *, claimed_by: str, **decision: Any,
) -> Dict[str, Any]:
    """Make the caller's decision on a proposal (``repair_proposals.decide``), or raise 404 / 409 / 422 / 503."""
    found = await _own_proposal(db, request, proposal_id)
    who = _decision_maker(request, claimed_by).strip()
    if not who:
        raise HTTPException(status_code=422, detail="approver is empty: a decision is recorded under a name")
    try:
        await repair_proposals.decide(db, found, who=who, baseline=await _baseline_name(found), **decision)
    except repair_proposals.DecisionRefused as exc:
        raise HTTPException(status_code=409, detail=f"Proposal '{proposal_id}' {exc}") from None
    except repair_proposals.DecisionNotRecorded as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    # Read again: a baseline registered in the meantime ends an approval that was only just made.
    proposal = repair_proposals.serialize(found, await _baseline_name(found))
    return {"status": proposal["status"], "proposal": proposal}


async def _baseline_name(p: RepairProposal) -> Optional[str]:
    return (await _baseline_names(p.source_id, [p.column_name]))[p.column_name]


@app.get("/uasr/proposals/{proposal_id}")
async def proposal_detail(proposal_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    """One proposal. Another tenant's answers exactly like a missing one."""
    found = await _own_proposal(db, request, proposal_id)
    await repair_proposals.settle(db, RepairProposal.id == proposal_id)
    await db.refresh(found)
    return {"proposal": repair_proposals.serialize(found, await _baseline_name(found))}


@app.post("/uasr/proposals/{proposal_id}/approve")
async def approve_proposal(
    proposal_id: str, req: ProposalApprovalRequest, request: Request, db: AsyncSession = Depends(get_db),
):
    """Approve a proposed repair for its source: from the next batch on, UASR applies it whenever the batch still
    proves it, until the approval lapses (``expires_in_days``, 90 by default), is revoked, or the source gets another
    baseline. A proposal whose approval ended, or that was rejected, can be approved again. The approver vouches that the
    feed is in this unit and this currency."""
    return await _decide_proposal(
        db, request, proposal_id, to=repair_proposals.APPROVED, claimed_by=req.approver, note=req.note,
        expires_in=timedelta(days=req.expires_in_days))


@app.post("/uasr/proposals/{proposal_id}/reject")
async def reject_proposal(
    proposal_id: str, req: RejectionRequest, request: Request, db: AsyncSession = Depends(get_db),
):
    """Reject a pending proposal: its batches keep being held, and it stops showing as pending."""
    return await _decide_proposal(
        db, request, proposal_id, to=repair_proposals.REJECTED, claimed_by=req.approver, note=req.reason)


@app.post("/uasr/proposals/{proposal_id}/revoke")
async def revoke_proposal(
    proposal_id: str, req: RejectionRequest, request: Request, db: AsyncSession = Depends(get_db),
):
    """End an approval: the next batch that needs the repair is held. The proposal stays revoked, which is a person's
    decision, until someone approves it again."""
    return await _decide_proposal(
        db, request, proposal_id, to=repair_proposals.REVOKED, claimed_by=req.approver, note=req.reason)


@app.get("/uasr/metrics")
async def get_metrics(window_seconds: Optional[float] = None):
    """Compute and return the Hᵤ healing report."""
    report = _tracker.compute(window_seconds)
    return {
        "hu_score": report.hu_score,
        "total_sources": report.total_sources,
        "total_events": report.total_events,
        "resolved_events": report.resolved_events,
        "global_resolution_rate": report.global_resolution_rate,
        "global_avg_latency": report.global_avg_latency,
        "computed_at": report.computed_at,
        "trend": report.trend,
        "per_source": [
            {
                "source_id": s.source_id,
                "total_events": s.total_events,
                "resolved_events": s.resolved_events,
                "failed_events": s.failed_events,
                "avg_latency": s.avg_latency,
                "resolution_rate": s.resolution_rate,
                "healing_contribution": s.healing_contribution,
                "by_drift_type": s.by_drift_type,
            }
            for s in report.per_source
        ],
    }


@app.get("/uasr/metrics/history")
async def get_metrics_history(limit: Annotated[int, Query(ge=1, le=_MAX_LIST_LIMIT)] = 50, db: AsyncSession = Depends(get_db)):
    """Return persisted Hᵤ history for trend analysis."""
    result = await db.execute(
        select(HealingMetric).order_by(HealingMetric.created_at.desc()).limit(limit)
    )
    rows = result.scalars().all()
    return {
        "history": [
            {
                "id": r.id,
                "domain": r.domain,
                "period_start": r.period_start.isoformat(),
                "period_end": r.period_end.isoformat(),
                "total_drift_events": r.total_drift_events,
                "resolved_anomalies": r.resolved_anomalies,
                "recovery_rate": r.recovery_rate,
                "hu_score": r.hu_score,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ],
        "count": len(rows),
    }


@app.get("/uasr/metrics/alerts")
async def get_alerts(hu_floor: float = 0.3, resolution_floor: float = 0.5):
    """Check healing metric alert thresholds."""
    alerts = _tracker.check_alerts(hu_floor, resolution_floor)
    return {"alerts": alerts, "count": len(alerts)}


@app.get("/uasr/correlation")
async def get_correlation(
    request: Request, window_seconds: Optional[float] = None, min_sources: Optional[int] = None,
):
    """Cross-source drift correlation (candidate #5): are N+ distinct
    sources currently drifting within the same window? Report-only -- a
    time-window heuristic, not causal inference; see
    ``metrics.CorrelatedIncident``. Query params override this node's
    configured ``UASR_CORRELATION_*`` defaults for a one-off check; omit
    them to use the deployment's own settings.
    """
    # BUG-354: the incident is computed over the caller's own sources only. Filtering
    # just source_ids afterwards still leaked other tenants' drift types, timestamps
    # and (by probing min_sources) how many of their sources were drifting.
    tenant = caller_tenant(request)
    incident = _tracker.detect_correlation(
        window_seconds, min_sources,
        source_filter=None if tenant is None else (lambda sid: owns_source(tenant, sid)),
    )
    # A tenant with fewer than two drifting sources has nothing cross-source to see.
    if incident is None or (tenant is not None and len(incident.source_ids) < 2):
        return {"correlated": False}
    return {
        "correlated": True,
        "source_ids": incident.source_ids,
        "drift_types": incident.drift_types,
        "window_seconds": incident.window_seconds,
        "earliest_event_at": incident.earliest_event_at,
        "detected_at": incident.detected_at,
    }


@app.post("/uasr/gate/check")
async def gate_check(req: GateCheckRequest, request: Request):
    """Run the semantic gate on a batch without triggering recovery."""
    req.source_id = scoped_source(caller_tenant(request), req.source_id)
    batch = BatchPayload(
        source_id=req.source_id,
        batch_id=req.batch_id or f"gate_{req.source_id}",
        columns=req.columns or (list(req.rows[0].keys()) if req.rows else []),
        rows=req.rows,
    )
    decision = _gateway.check(batch)
    return decision.to_dict()


@app.post("/uasr/rollback")
async def rollback_shim(req: RollbackRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """Rollback the most recently deployed shim for a source."""
    req.source_id = scoped_source(caller_tenant(request), req.source_id)
    await _sync_shims(req.source_id)
    deployed = _loop.get_deployed_shims(req.source_id)
    removed_code = deployed[-1] if deployed else None
    success = _loop.rollback_last_shim(req.source_id)
    if not success:
        raise HTTPException(
            status_code=404,
            detail=f"No deployed shims found for source '{req.source_id}'",
        )

    # Mark the record of the shim that was actually removed (BUG-266).
    recovery_id = await mark_shim_rolled_back(req.source_id, removed_code)

    return {"status": "rolled_back", "source_id": req.source_id, "recovery_id": recovery_id}


@app.get("/uasr/shims/{source_id}")
async def list_shims(source_id: str, request: Request):
    """List all currently deployed shims for a source."""
    source_id = scoped_source(caller_tenant(request), source_id)
    await _sync_shims(source_id)
    shims = _loop.get_deployed_shims(source_id)
    return {
        "source_id": source_id,
        "deployed_shims": len(shims),
        "shims": [{"index": i, "code_preview": s[:200]} for i, s in enumerate(shims)],
    }


@app.get("/uasr/references/{source_id}")
async def list_references(source_id: str, request: Request):
    """List all reference embedding versions for a source."""
    source_id = scoped_source(caller_tenant(request), source_id)
    versions = _gateway.reference_versions(source_id)
    return {"source_id": source_id, "versions": versions}


@app.get("/uasr/receipts/keys")
async def receipt_keys() -> Dict[str, Any]:
    """The public keys that receipts are signed with, each with the dates it was current and its
    status (``active``, ``retired`` or ``revoked``). A receipt names the key that signed it."""
    try:
        return {"keys": await asyncio.to_thread(default_keyring().public_keys)}
    except KeyringError:
        logger.exception("the receipt keyring is unreadable")
        raise HTTPException(status_code=503, detail="the receipt signing keys cannot be read; see the service log")


@app.get("/uasr/sources")
async def list_sources(request: Request, db: AsyncSession = Depends(get_db)):
    """List all sources that have ever been monitored."""
    tenant = caller_tenant(request)
    result = await db.execute(
        select(DriftEvent.source_id).distinct()
    )
    db_sources = [row[0] for row in result.all()]
    baselines = await asyncio.to_thread(lambda: _detector._baselines)
    memory_sources = list(baselines.keys())
    all_sources = [sid for sid in set(db_sources + memory_sources) if owns_source(tenant, sid)]
    return {
        "sources": [
            {
                "source_id": sid,
                "has_active_baseline": sid in baselines,
                "deployed_shims": len(_loop.get_deployed_shims(sid)),
            }
            for sid in all_sources
        ],
        "count": len(all_sources),
    }


@app.post("/uasr/canary/{source_id}/clear")
async def clear_canary_rollback(source_id: str, req: CanaryClearRequest, request: Request) -> Dict[str, Any]:
    """Lift a rollback the post-heal canary made for one of the caller's sources.

    A rollback is otherwise final, so a false one (a regression verdict that later
    turns out wrong) would quarantine every batch the repair could prove, for good
    (review of bb2bbac). The row is kept as ``cleared`` with who cleared it; the repair
    is then proven again on the next batch and watched afresh. 404 when the source
    has no such rollback (or is another tenant's: BUG-263)."""
    source_id = scoped_source(caller_tenant(request), source_id)
    async with _canary.lock(source_id):
        await _sync_canary(source_id)
        try:
            cleared = await _canary.clear(
                source_id, (req.type, req.column, req.param),
                _decision_maker(request, req.approver), req.note)
        except Exception as exc:
            logger.error("UASR could not clear canary rollback for %s (%s: %s)",
                         source_id, type(exc).__name__, exc)
            raise HTTPException(status_code=503, detail="the rollback could not be cleared, retry later") from exc
    if cleared is None:
        raise HTTPException(status_code=404, detail="no such rolled-back repair for this source")
    return {"source_id": source_id, "cleared": cleared.to_dict()}


@app.get("/uasr/mapek/status")
async def mapek_status(request: Request) -> Dict[str, Any]:
    """Surface the MAPE-K worker's real state and the caller's canary (BUG-565).

    ``input`` is queue | kafka | none, and ``running`` is true only while the
    consumer task is alive -- not merely because UASR_MAPEK_ENABLED is set.
    Operators rely on this to confirm the worker actually came up after a deploy;
    service ``/health`` only proves the HTTP layer is alive. ``canary`` lists the
    watched and rolled-back repairs of the caller's own sources only (BUG-263).
    """
    mode = _mapek_input()
    common = {
        "post_heal_validation_batches": _canary.batches_required,
        "canary": await _canary.visible(caller_tenant(request)),
    }
    if _mapek_worker is None:
        reason = (
            "UASR_MAPEK_ENABLED not set" if mode == "none"
            else "Kafka worker not connected yet (see service logs)" if mode == "kafka"
            else "worker failed to start (see service logs)"
        )
        return {"input": mode, "running": False, "paused": False, "depth": None, "processed": 0,
                "dropped": 0, "last_error": None, "reason": reason, **common}
    status = {**_mapek_worker.status(), **common}
    if _mapek_worker.input == "queue":
        return status
    cfg = _mapek_worker._cfg
    return {
        **status,
        "config": {
            "topic": cfg.topic,
            "group_id": cfg.group_id,
            "source_id": cfg.source_id,
            "table": cfg.table_name,
            "duckdb_path": cfg.duckdb_path,
            "batch_size": cfg.batch_size,
            "batch_window_seconds": cfg.batch_window_seconds,
            "pause_on_severity": cfg.pause_on_severity.value,
        },
    }


@app.get("/uasr/deployment")
async def uasr_deployment() -> Dict[str, Any]:
    """Surface the active deployment mode: state backend, repair backend,
    concurrency limits, and this node id. Lets an operator confirm a fleet
    is actually running distributed (Redis state + cross-node admission) vs.
    silently single-node."""
    summary = deployment_summary()
    summary["repair_backend_class"] = (
        type(_repair_scheduler).__name__ if _repair_scheduler is not None else None
    )
    summary["state_store_class"] = (
        type(_detector._store).__name__ if hasattr(_detector, "_store") else None
    )
    summary["schema_intent_enabled"] = _SCHEMA_INTENT_ENABLED
    summary["schema_intent_default_ttl_seconds"] = _SCHEMA_INTENT_DEFAULT_TTL_SECONDS
    return summary


@app.post("/uasr/mapek/resume")
async def mapek_resume(request: Request) -> Dict[str, Any]:
    """Manual unpause after operator-triaged drift recovery.

    When a recovery loop fails (e.g. shim validation never converges) the
    worker stays paused — offsets preserved — so a human can inspect
    the drift event and explicitly resume.
    """
    # BUG-270: the worker is shared by the whole deployment; any caller could lift
    # its safety pause.
    _require_admin(request)
    if _mapek_worker is None:
        raise HTTPException(status_code=409, detail="MAPE-K worker is not running")
    if not _mapek_worker.is_paused:
        return {"resumed": False, "reason": "worker was not paused"}
    _mapek_worker.resume()
    return {"resumed": True}

# âââ Operator dashboard (static single-page console) âââ
@app.get("/", include_in_schema=False)
@app.get("/dashboard", include_in_schema=False)
async def uasr_dashboard() -> Any:
    """Serve the self-contained operator console (polls the REST API)."""
    from pathlib import Path

    from fastapi.responses import HTMLResponse

    html_path = Path(__file__).parent / "static" / "dashboard.html"
    if not html_path.is_file():
        raise HTTPException(status_code=404, detail="dashboard not found")
    return HTMLResponse(html_path.read_text(encoding="utf-8"))
