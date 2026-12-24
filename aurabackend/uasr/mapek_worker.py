"""
UASR MAPE-K Self-Healing Worker
================================
Polls a Kafka topic, micro-batches events into Parquet, atomically loads them
into DuckDB, and runs the existing DriftDetector + RecoveryLoop on every batch.

The five MAPE-K phases map onto methods of ``MAPEKWorker``:

    Monitor  → ``_monitor_pull_batch``     poll Kafka, build a BatchPayload
    Analyze  → ``_analyze_detect_drift``   run DriftDetector
    Plan     → ``_plan_recovery``          invoke RecoveryLoop on drift
    Execute  → ``_execute_persist`` /      either persist the batch or
               ``_execute_recovery``       pause + run recovery + replay
    Knowledge→ ``_knowledge_update`` /     update baseline + in-memory metrics,
               ``persist_recovery_row``    and write DriftEvent + RecoveryRecord
                                            (uasr/recovery_persistence.py) --
                                            every recovery
                                            attempt (deployed, pending, failed)
                                            is visible to GET /uasr/recovery/*
                                            and the Healing Queue UI, matching
                                            what POST /uasr/ingest does for the
                                            HTTP path (best-effort: a DB hiccup
                                            here never blocks message processing).

The "pause consumer → run LLM recovery → restart" requirement is satisfied by
``asyncio.Event``-gated polling: when ``_paused`` is set, the worker stops
calling ``getmany`` but does **not** close the consumer (offsets are
preserved). The recovery deploys a shim into ``RecoveryLoop._deployed_shims``;
on resume, future batches pass through ``loop.apply_shims`` before drift
detection so the same drift never re-fires.

Input. ADR-002 decision 3 / BUG-565: the free-tier box has no broker, so by
default the worker consumes an in-process ``asyncio.Queue`` that ``/uasr/heal``
and ``/uasr/ingest`` feed (``start_queue`` / ``submit``) instead of Kafka. Those
handlers already ran Monitor/Analyze/Plan/Execute on the batch, because the caller
needs its rows back, and they already decided and persisted the post-heal canary
(``repair_canary``) under the source's lock. A queue item is that outcome, so a
lagging or overflowing queue loses an announcement, never a fault (the drift event
is in the DB) or a rollback (the ROLLED_BACK row is in the DB). Kafka (``start``) is
used only when ``UASR_KAFKA_SERVERS`` is set.

Atomic DuckDB writes: each batch is staged to a Parquet temp file, then
``read_parquet → INSERT`` runs inside a single DuckDB transaction. If the
connection or process dies mid-write the transaction rolls back — readers
never see a partial batch.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

from shared.sql_identifiers import quote_identifier

from .cross_source_heal import attempt_cross_source_heal
from .drift_detector import DriftDetector
from .metrics import HealingMetricTracker
from .models import (
    BatchPayload,
    DriftDetectionResult,
    DriftSeverity,
    DriftType,
    RecoveryLoopResult,
    RecoveryStatus,
    infer_schema_snapshot,
    set_transformed_rows,
)
from .numeric_heal_controller import HealState, NumericHealController
from .numeric_semantics import (
    NumericSemanticAnalyzer,
    numeric_columns_from_rows,
)
from .recovery_loop import RecoveryLoop
from .recovery_persistence import (
    end_standing_shims,
    load_deployed_shims,
    mark_shim_rolled_back,
    persist_recovery_row,
)

logger = logging.getLogger("uasr.mapek_worker")

# Optional deps — handled lazily so unit tests don't require Kafka / pyarrow / duckdb
try:
    from aiokafka import AIOKafkaConsumer  # type: ignore
    _AIOKAFKA_AVAILABLE = True
except ImportError:  # pragma: no cover
    AIOKafkaConsumer = None  # type: ignore[assignment]
    _AIOKAFKA_AVAILABLE = False


# ── Config ────────────────────────────────────────────────────────────

def _decode_event(raw: Optional[bytes]) -> Any:
    """Deserialize one Kafka record value; None for a record that cannot be read.

    BUG-414: aiokafka runs the deserializer inside its record generator, before the
    position moves past the record. An exception there (a tombstone's None value,
    non-UTF-8 bytes, non-JSON text) made every later getmany() for that partition
    raise on the same offset, so the worker stopped consuming while still reporting
    itself as running. Returning None lets the position advance; the batch builder
    only keeps dict values, so the record is skipped.
    """
    if raw is None:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        logger.warning("Skipping a Kafka record that is not UTF-8 JSON (%d bytes)", len(raw))
        return None


@dataclass
class MAPEKConfig:
    """Configuration for one MAPE-K worker instance."""

    # Kafka
    bootstrap_servers: str = field(default_factory=lambda: os.getenv("UASR_KAFKA_SERVERS", "localhost:9092"))
    topic: str = field(default_factory=lambda: os.getenv("UASR_KAFKA_TOPIC", "aura.uasr.events"))
    group_id: str = field(default_factory=lambda: os.getenv("UASR_KAFKA_GROUP", "aura-uasr-mapek"))
    auto_offset_reset: str = "latest"

    # Source identity & target
    source_id: str = "default"
    duckdb_path: str = field(default_factory=lambda: os.getenv("UASR_DUCKDB_PATH", "data/uasr_lake.duckdb"))
    table_name: str = "uasr_events"

    # Micro-batching
    batch_size: int = 200
    batch_window_seconds: float = 5.0

    # Parquet staging
    parquet_dir: str = field(default_factory=lambda: os.getenv("UASR_PARQUET_DIR", "data/uasr_parquet"))

    # Recovery
    pause_on_severity: DriftSeverity = DriftSeverity.MEDIUM

    # ── Sprint S18.1 opt-in: Wasserstein-Martingale drift detector ───
    use_martingale_detector: bool = False
    martingale_alpha: float = 0.001
    martingale_baseline_window: int = 100
    martingale_alarm_severity_high: bool = False

    # ── Sprint S18.1c opt-in: Kramer-Magee canary ShimRouter ──────
    # When True, shim deployment uses gradual canary routing instead
    # of the pause/resume mechanism. Batch ingestion continues
    # uninterrupted; new shims receive a small initial traffic share
    # and are promoted or reverted based on drift re-detection.
    use_shim_router: bool = False
    shim_router_canary_initial_weight: float = 0.1

    # ── Phase-1b opt-in: numeric semantic drift channel ───────────
    # When True, each batch's numeric columns are analyzed by the
    # NumericSemanticAnalyzer as a SEPARATE, inference-only channel.
    # It emits a numeric-drift signal (and an un-applied heal proposal
    # for detected unit/scale errors) but NEVER mutates data and NEVER
    # participates in the pause/recovery decision — Phase 1 is
    # observe-only. A per-source baseline is auto-registered from the
    # first ``numeric_baseline_batches`` batches the primary detector
    # deems healthy (no drift). Default OFF.
    use_numeric_semantics: bool = False
    numeric_baseline_batches: int = 15

    # ── Phase-2 opt-in: verified numeric auto-heal ────────────────
    # When True (and ``use_numeric_semantics`` is also True), an accepted
    # heal proposal is routed through the NumericHealController's
    # sequential-verification + two-sided-commit gate. A transform is
    # applied to the batch ONLY after it re-earns acceptance on
    # ``numeric_heal_k_confirm`` consecutive batches, and is auto-reverted
    # once the raw stream is healthy again for ``numeric_heal_revert_patience``
    # batches. A legitimate regime change never passes the gate, so it is
    # alerted but never healed. Every commit/abort/revert writes a
    # SHA-256 audit record. Default OFF — Phase 1b stays observe-only unless
    # this is explicitly enabled.
    numeric_auto_heal: bool = False
    numeric_heal_k_confirm: int = 3
    numeric_heal_revert_patience: int = 3

    # ── Candidate #5 opt-in: cross-source auto-heal fan-out ───────
    # Mirrors service.py's module-level _CORRELATION_WINDOW_SECONDS /
    # _CORRELATION_AUTO_HEAL (both resolved from the same
    # runtime_config.correlation_flags()) so the Kafka path honors the
    # identical UASR_CORRELATION_* env vars as the HTTP path. Plain
    # False/0.0 defaults here, not a default_factory reading the
    # environment directly -- same reasoning as numeric_auto_heal above:
    # an inline ``MAPEKConfig()`` must resolve to genuinely off, and only
    # ``service._mapek_config()`` (the one seam every deployment actually
    # goes through) wires the env value in.
    correlation_window_seconds: float = 0.0
    correlation_auto_heal: bool = False


# ── Progress callback signature ───────────────────────────────────────
# (phase, message, payload) → awaitable
ProgressCb = Callable[[str, str, Dict[str, Any]], Awaitable[None]]


# BUG-565: bounded so a stalled worker cannot grow memory without limit on the 1 GB
# box. An item is a verdict, not the rows, so 1000 of them is small.
QUEUE_MAXSIZE = 1000


@dataclass(frozen=True)
class QueueItem:
    """One batch an HTTP handler already processed, handed to the worker.

    ``source_id`` is the tenant-scoped id (BUG-263) the handler resolved.
    ``rolled_back`` lists the canary rollbacks the handler already persisted for it.
    """

    kind: str  # "heal" | "ingest"
    source_id: str
    batch_id: str
    drift: DriftDetectionResult
    rolled_back: tuple = ()


def _numeric_column_samples(batch: BatchPayload) -> Dict[str, List[float]]:
    """Extract per-column numeric sample lists from a batch's rows.

    Shared by ``_analyze_martingale`` (feeding ``update()``) and
    ``_knowledge_update``'s martingale re-baseline (DSR-009) so both call
    sites agree on what "a column's samples" means: skip strings, None,
    dicts, bools — only Wasserstein-comparable numeric values. A column
    with zero numeric values across the whole batch is omitted.
    """
    col_samples: Dict[str, List[float]] = {}
    for col in batch.columns:
        samples: List[float] = []
        for r in batch.rows:
            v = r.get(col)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                samples.append(float(v))
        if samples:
            col_samples[col] = samples
    return col_samples


def _make_canary_transform(shim_code: str) -> Callable[[str, List[Dict[str, Any]]], List[Dict[str, Any]]]:
    """Wrap a shim's sandboxed code as a ShimRouter transform callable.

    Module-level (not a method) because it closes over nothing from
    ``MAPEKWorker`` -- shared by the normal canary-deploy path and the
    cross-source-heal canary path so they wrap a borrowed shim identically
    to a freshly-generated one.
    """
    def transform(source_id: str, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return RecoveryLoop._sandbox_execute(shim_code, rows)
    return transform


# ── Worker ────────────────────────────────────────────────────────────

class MAPEKWorker:
    """One self-healing pipeline tied to a single Kafka topic + DuckDB table."""

    def __init__(
        self,
        config: MAPEKConfig,
        detector: Optional[DriftDetector] = None,
        recovery_loop: Optional[RecoveryLoop] = None,
        metrics: Optional[HealingMetricTracker] = None,
        progress_cb: Optional[ProgressCb] = None,
        repair_scheduler: Optional[Any] = None,
        shared_shim_registry: bool = False,
    ) -> None:
        self._cfg = config
        self._shared_shim_registry = shared_shim_registry
        self._detector = detector or DriftDetector()
        self._loop = recovery_loop or RecoveryLoop(self._detector)
        self._metrics = metrics or HealingMetricTracker()
        self._progress_cb = progress_cb

        # R4 — optional global repair scheduler. When multiple pipelines share
        # one process, injecting a shared ``RepairScheduler`` bounds the total
        # number of concurrent recoveries hitting the shared backend (LLM +
        # sandbox) and admits them in drift-severity priority order. When None
        # (the default, one-worker-per-process), recovery is awaited directly
        # with identical behaviour to before.
        self._repair_scheduler = repair_scheduler

        # Sprint S18.1 — lazily initialise the martingale drift channel
        # ONLY when the flag is on. Keeps the import + state allocation
        # off the hot path for the (default) IQR-only deployment.
        #
        # DSR-009 (2026-09-11): swapped WassersteinMartingaleDetector's
        # empirical Azuma-Hoeffding bound for ConformalMartingaleRegistry's
        # anytime-valid test martingale (Ville's inequality) -- see
        # conformal_martingale.py's module docstring for the statistical
        # case. `martingale_baseline_window` (batches to warm up the
        # active phase) maps to the new detector's `warmup` (batches to
        # populate the conformal calibration set) -- same role, different
        # underlying math. Call-site shape in _analyze_martingale below is
        # unchanged: the new registry exposes the same
        # register_baseline/update/diagnostics/baseline_stats surface.
        self._martingale: Optional[Any] = None
        if self._cfg.use_martingale_detector:
            from .conformal_martingale import ConformalMartingaleRegistry
            self._martingale = ConformalMartingaleRegistry(
                alpha=self._cfg.martingale_alpha,
                warmup=self._cfg.martingale_baseline_window,
            )

        # Sprint S18.1c — lazily initialise the ShimRouter when opted in.
        # Canary routing replaces pause/resume for shim deployment:
        # batch ingestion continues; new shims get a fractional traffic
        # share that grows or reverts based on drift re-detection.
        self._shim_router: Optional[Any] = None
        if self._cfg.use_shim_router:
            from .shim_router import ShimRouter
            self._shim_router = ShimRouter()

        # Phase-1b — numeric semantic analyzer (inference-only channel).
        # ``_numeric_healthy_buffer`` accumulates healthy-batch column
        # samples per "source_id:column" key until a baseline is fit.
        self._numeric_analyzer: Optional[NumericSemanticAnalyzer] = None
        self._numeric_healthy_buffer: Dict[str, List[Any]] = {}
        if self._cfg.use_numeric_semantics:
            self._numeric_analyzer = NumericSemanticAnalyzer()

        # Phase-2 — verified numeric auto-heal. Only instantiated when both
        # ``use_numeric_semantics`` and ``numeric_auto_heal`` are on. The
        # controller shares the analyzer's per-source ``NumericBaseline``s
        # (mirrored in on baseline registration) and gates every repair
        # through sequential verification + two-sided commit.
        self._numeric_healer: Optional[NumericHealController] = None
        if self._cfg.use_numeric_semantics and self._cfg.numeric_auto_heal:
            self._numeric_healer = NumericHealController(
                k_confirm=self._cfg.numeric_heal_k_confirm,
                revert_patience=self._cfg.numeric_heal_revert_patience,
            )

        self._consumer: Any = None
        self._duckdb_con: Any = None
        # Whether the sink table has been created this process. Guards against
        # re-running CREATE TABLE on every batch, which reopens a catalog
        # write-write conflict window whenever multiple workers share one
        # DuckDB file (concurrent multi-pipeline healing). See
        # _write_duckdb_atomic.
        self._table_ready: bool = False

        # Lifecycle gates
        self._running = False
        self._paused = asyncio.Event()
        self._paused.set()  # set = NOT paused (consumer may run)
        self._stop_signal = asyncio.Event()
        # Set when the loop parked itself with a batch read but not committed (failed
        # recovery, loop error): the consumer must go back to the last committed
        # offsets on resume, or that batch is silently skipped.
        self._needs_rewind = False
        self._last_error: Optional[str] = None

        self._task: Optional[asyncio.Task] = None

        # BUG-565: what feeds this worker and what it has done, for an honest
        # /uasr/mapek/status. "kafka" until start_queue() switches it.
        self._input = "kafka"
        self._queue: Optional[asyncio.Queue] = None
        self._processed = 0
        self._dropped = 0

    # ── Lifecycle ─────────────────────────────────────────────────────

    async def start(self) -> None:
        if self._running:
            return
        if not _AIOKAFKA_AVAILABLE:
            raise RuntimeError("aiokafka not installed — pip install aiokafka")

        consumer = AIOKafkaConsumer(
            self._cfg.topic,
            bootstrap_servers=self._cfg.bootstrap_servers,
            group_id=self._cfg.group_id,
            auto_offset_reset=self._cfg.auto_offset_reset,
            enable_auto_commit=False,
            value_deserializer=_decode_event,
        )
        duckdb_con = None
        try:
            await consumer.start()
            duckdb_con = self._open_duckdb()
            Path(self._cfg.parquet_dir).mkdir(parents=True, exist_ok=True)
        except Exception:
            # BUG-067: consumer.start() can allocate sockets/background tasks
            # before the bootstrap handshake itself fails (e.g. this box's
            # Kafka-unreachable case, retried every 60s forever by
            # service._mapek_worker_bootstrap) -- stop() releases those
            # before we drop the reference, or aiokafka's own finalizer logs
            # "Unclosed AIOKafkaConsumer" on every single retry. The same
            # cleanup now also covers a failure in _open_duckdb()/mkdir()
            # AFTER the consumer started: self._running/self._consumer are
            # only assigned once every step below has succeeded, so an
            # exception here previously left the consumer already-started
            # but unreachable (self._running still False makes stop() a
            # no-op) -- and _mapek_worker_bootstrap's retry loop constructs
            # a brand-new MAPEKWorker each attempt, abandoning this
            # instance (and its live consumer) permanently.
            if duckdb_con is not None:
                try:
                    duckdb_con.close()
                except Exception:
                    pass
            try:
                await consumer.stop()
            except Exception:
                pass
            raise

        self._consumer = consumer
        self._duckdb_con = duckdb_con
        self._running = True
        self._stop_signal.clear()
        self._task = asyncio.create_task(self._run_forever(), name=f"uasr-mapek-{self._cfg.source_id}")
        await self._emit("started", f"MAPE-K worker online for {self._cfg.topic}", {})

    async def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._stop_signal.set()
        # A task that already ended has nothing to wait for, and awaiting a cancelled
        # one would raise CancelledError into the caller's shutdown as if the caller
        # itself had been cancelled.
        if self._task and not self._task.done():
            # BUG-268: a loop task that ended with an exception (or did not finish in
            # time) used to re-raise here, skipping the consumer / DuckDB cleanup below.
            try:
                await asyncio.wait_for(self._task, timeout=15.0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("MAPE-K loop did not end cleanly on stop: %r", exc)
        elif self._task and not self._task.cancelled() and self._task.exception() is not None:
            # Retrieve a dead loop's exception, or it is lost (asyncio only warns
            # "never retrieved" at garbage collection).
            logger.warning("MAPE-K loop had already died: %r", self._task.exception())
        if self._consumer:
            await self._consumer.stop()
        if self._duckdb_con is not None:
            try:
                self._duckdb_con.close()
            except Exception as exc:
                logger.debug("duckdb close on shutdown failed: %s", exc)
        await self._emit("stopped", "MAPE-K worker shut down", {})

    async def start_queue(self, maxsize: int = QUEUE_MAXSIZE) -> None:
        """Consume the in-process queue instead of Kafka (ADR-002 decision 3).

        Opens no consumer and no DuckDB lake: the HTTP caller is the sink for its own
        rows, and copying every tenant's rows into one shared lake table would mix
        tenants for no reader.
        """
        if self._running:
            return
        self._input = "queue"
        self._queue = asyncio.Queue(maxsize=maxsize)
        self._running = True
        self._stop_signal.clear()
        self._task = asyncio.create_task(self._run_queue_forever(), name="uasr-mapek-queue")
        await self._emit("started", "MAPE-K worker online (in-process queue)", {})

    def submit(self, item: QueueItem) -> None:
        """Enqueue without ever blocking the request that produced ``item``.

        When the queue is full the OLDEST item is dropped and counted: a request must
        never wait on the worker (BUG-565), and everything an item reports is already
        durable, so dropping one loses only its announcement.
        """
        if self._queue is None or not self._running:
            return
        if self._queue.full():
            self._queue.get_nowait()
            self._dropped += 1
            logger.warning("MAPE-K queue full (%d); dropped the oldest item", self._queue.maxsize)
        self._queue.put_nowait(item)

    @property
    def input(self) -> str:
        return self._input

    def status(self) -> Dict[str, Any]:
        """The worker's real state: the task must be alive, not just started."""
        return {
            "input": self._input,
            "running": self._running and self._task is not None and not self._task.done(),
            "paused": self.is_paused,
            "depth": self._queue.qsize() if self._queue is not None else None,
            "processed": self._processed,
            "dropped": self._dropped,
            "last_error": self._last_error,
        }

    def pause(self, reason: str = "") -> None:
        if self._paused.is_set():
            self._paused.clear()
            logger.warning("MAPE-K worker paused: %s", reason or "manual")

    def resume(self) -> None:
        if not self._paused.is_set():
            self._last_error = None
            self._paused.set()
            logger.info("MAPE-K worker resumed")

    @property
    def is_paused(self) -> bool:
        return not self._paused.is_set()

    # ── Main loop ─────────────────────────────────────────────────────

    async def _wait_until_runnable(self) -> bool:
        """Block while paused. False means the worker was stopped while waiting."""
        if not self._paused.is_set():
            resumed = asyncio.ensure_future(self._paused.wait())
            stopped = asyncio.ensure_future(self._stop_signal.wait())
            try:
                await asyncio.wait({resumed, stopped}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                resumed.cancel()
                stopped.cancel()
        return not self._stop_signal.is_set()

    async def _rewind_to_committed(self) -> None:
        """Re-read from the last committed offsets (the parked batch was never committed)."""
        try:
            await self._consumer.seek_to_committed()
        except Exception as exc:
            logger.warning("Kafka seek_to_committed failed on resume: %s", exc)

    async def _run_forever(self) -> None:
        """Supervise the loop. BUG-268: an unexpected exception used to end the task
        silently -- the worker still reported 'running', consumed nothing, and was
        never restarted. Now it pauses (visible in /uasr/mapek/status), records the
        error, and waits for an operator to resume, like a failed recovery does."""
        while not self._stop_signal.is_set():
            try:
                await self._run_loop()
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("MAPE-K loop error; pausing until an operator resumes")
                self._last_error = type(exc).__name__  # the traceback is in the log above
                self._needs_rewind = True
                self.pause(reason="loop error")
                try:
                    await self._emit("worker_error", "MAPE-K loop error; consumer paused", {"error": type(exc).__name__})
                except Exception:
                    logger.debug("could not emit worker_error", exc_info=True)

    async def _next_queue_item(self) -> Optional[QueueItem]:
        """The next item, or None once the worker is stopped."""
        assert self._queue is not None
        if not await self._wait_until_runnable():
            return None
        got = asyncio.ensure_future(self._queue.get())
        stopped = asyncio.ensure_future(self._stop_signal.wait())
        try:
            await asyncio.wait({got, stopped}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopped.cancel()
        if got.done():
            return got.result()
        got.cancel()
        return None

    async def _run_queue_forever(self) -> None:
        """Queue consumer. One bad item is logged and recorded in ``last_error``; it
        never stops the loop, because a stopped consumer would only fill and drop."""
        while True:
            item = await self._next_queue_item()
            if item is None:
                return
            try:
                await self._process_queue_item(item)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("MAPE-K queue item failed: source=%s batch=%s", item.source_id, item.batch_id)
                self._last_error = type(exc).__name__  # the traceback is in the log above
            finally:
                self._processed += 1

    async def _process_queue_item(self, item: QueueItem) -> None:
        """Announce one HTTP batch's outcome. Nothing here decides or persists
        anything: the handler did both before answering (see the module docstring)."""
        await self._emit(
            "analyze",
            f"{item.kind}: drift={item.drift.drift_detected} type={item.drift.drift_type}",
            {"batch_id": item.batch_id, "source_id": item.source_id},
        )
        for watch in item.rolled_back:
            await self._emit(
                "auto_rollback",
                f"post-heal canary rolled back the {watch['type']} repair on "
                f"'{watch['column']}' for {item.source_id}",
                {"batch_id": item.batch_id, **watch},
            )

    async def _run_loop(self) -> None:
        try:
            while not self._stop_signal.is_set():
                # Pause-gate: blocks here while a recovery is in flight, or until an
                # operator resumes after a failed recovery / loop error.
                if not await self._wait_until_runnable():
                    break
                if self._needs_rewind:
                    self._needs_rewind = False
                    await self._rewind_to_committed()

                # ── Monitor ────────────────────────────────────────────
                batch = await self._monitor_pull_batch()
                if batch is None or not batch.rows:
                    continue

                if self._shared_shim_registry:
                    # BUG-467: a peer replica may have approved or rolled back a shim.
                    try:
                        self._loop.set_deployed_shims(
                            batch.source_id, await load_deployed_shims(batch.source_id))
                    except Exception as exc:
                        logger.error("could not re-read deployed shims for %s: %s", batch.source_id, exc)

                # Apply already-deployed shims so resolved drift doesn't re-fire.
                # S18.1c: when ShimRouter is active, use its weighted
                # canary routing instead of the recovery loop's linear
                # shim-chain application.
                routed = None
                if self._shim_router is not None:
                    try:
                        routed = await self._shim_router.apply(batch.source_id, batch.rows)
                        set_transformed_rows(batch, routed["rows"])
                    except Exception as exc:
                        # ShimRouter.apply() returns a normal dict for "no
                        # routes yet" — it only raises on a genuine canary-shim
                        # transform() failure. Fall back to raw rows but name
                        # the real cause instead of silently swallowing it.
                        logger.warning(
                            "canary-shim transform failed for source=%s, using raw rows: %s",
                            batch.source_id, exc,
                        )
                        await self._emit(
                            "monitor",
                            f"canary-shim transform failed, using raw rows: {exc}",
                            {"batch_id": batch.batch_id, "source_id": batch.source_id},
                        )
                else:
                    standing = await self._loop.apply_standing_shims(batch)
                    if standing.wrong_rows is not None:
                        set_transformed_rows(batch, standing.wrong_rows)
                    if standing.ended:
                        await self._emit(
                            "repair_ended",
                            await end_standing_shims(batch.source_id, batch.batch_id, standing.ended),
                            {"batch_id": batch.batch_id, "source_id": batch.source_id},
                        )

                # ── Analyze ────────────────────────────────────────────
                # Offloaded like service.py's HTTP handlers: detect() can hit a
                # blocking Redis round-trip under the redis state backend, and
                # this loop shares the single uvicorn event loop with the app.
                drift = await asyncio.to_thread(self._analyze_detect_drift, batch)
                await self._emit(
                    "analyze",
                    f"drift={drift.drift_detected} type={drift.drift_type} severity={drift.severity}",
                    {"batch_id": batch.batch_id, "row_count": len(batch.rows)},
                )

                # DSR-007a/b: record which version ShimRouter picked for this
                # batch and what happened, so a causal estimate (DSR-007b)
                # has real (version, outcome) history to learn from instead
                # of comparing K candidates against one batch.
                #
                # Outcome is DriftDetector.baseline_distance(): a continuous
                # standardized distance from the registered baseline, always
                # computable (0.0 with no baseline yet) and independent of
                # which detector (classical or martingale) actually fired --
                # drift_detected (0/1) was DSR-007a's placeholder because it
                # was the only signal both detector paths always populated;
                # this replaces it with a real magnitude now that DSR-007b
                # needs more than a binary flag to estimate a treatment effect.
                if routed is not None:
                    now = time.time()
                    # Offloaded like _analyze_detect_drift above: both calls
                    # hit the same StateStore, which is a blocking Redis
                    # round-trip under the redis state backend.
                    outcome_distance = await asyncio.to_thread(
                        self._detector.baseline_distance, batch.source_id, batch
                    )
                    has_baseline = await asyncio.to_thread(
                        self._detector.has_baseline, batch.source_id
                    )
                    self._shim_router.record_outcome(
                        batch.source_id, routed["version"],
                        outcome_distance,
                        now,
                        {
                            "row_count": len(batch.rows),
                            "columns_count": len(batch.columns),
                            "hour_of_day": time.gmtime(now).tm_hour,
                            "has_baseline": float(has_baseline),
                        },
                    )

                # Post-heal validation: `drift` above already reflects data
                # AFTER apply_shims (line ~309), so this is the earliest point
                # that can tell "the last deploy healed it" from "it didn't."
                _last_shim = self._loop.watched_shim(batch.source_id)
                if self._loop.check_post_deploy(batch.source_id, drift):
                    # BUG-266: persist the revert, or startup re-deploys the shim.
                    try:
                        await mark_shim_rolled_back(batch.source_id, _last_shim)
                    except Exception as exc:
                        logger.error("could not persist auto-rollback for %s: %s", batch.source_id, exc)
                    await self._emit(
                        "auto_rollback",
                        f"post-heal validation failed for {batch.source_id}; shim auto-reverted",
                        {"batch_id": batch.batch_id, "drift_type": str(drift.drift_type)},
                    )

                # Phase-1b — numeric semantic channel (inference-only).
                # Runs AFTER the primary detector and does not influence the
                # pause/recovery decision below. Guarded so a bug here can
                # never take down the loop.
                if self._numeric_analyzer is not None:
                    try:
                        await self._analyze_numeric_semantics(batch, drift)
                    except Exception as exc:  # pragma: no cover
                        logger.debug("numeric-semantics channel skipped: %s", exc)

                if drift.drift_detected and self._should_pause(drift):
                    if self._shim_router is not None:
                        # ── S18.1c: canary-deploy (no pause) ──────────
                        recovery = await self._plan_recovery(drift, batch)
                        if recovery.status == RecoveryStatus.DEPLOYED and recovery.shim:
                            version = f"v_{recovery.recovery_id}"
                            await self._shim_router.add_canary(
                                batch.source_id,
                                version,
                                _make_canary_transform(recovery.shim.shim_code),
                                initial_weight=self._cfg.shim_router_canary_initial_weight,
                            )
                            await self._execute_persist(batch)
                            await self._knowledge_update(
                                batch, drift, recovery, batch_healed=False
                            )
                            await persist_recovery_row(batch, drift, recovery)
                            await self._emit(
                                "canary_deployed",
                                f"shim {version} deployed as canary (weight={self._cfg.shim_router_canary_initial_weight})",
                                {"recovery_id": recovery.recovery_id},
                            )
                        else:
                            await self._knowledge_update(batch, drift, recovery)
                            healed = await self._persist_and_maybe_cross_heal(batch, drift, recovery)
                            if healed is not None and healed.status == RecoveryStatus.DEPLOYED and healed.shim:
                                version = f"v_{healed.recovery_id}"
                                await self._shim_router.add_canary(
                                    batch.source_id,
                                    version,
                                    _make_canary_transform(healed.shim.shim_code),
                                    initial_weight=self._cfg.shim_router_canary_initial_weight,
                                )
                                await self._execute_persist(batch)
                                await self._emit(
                                    "cross_source_healed",
                                    f"borrowed shim {version} deployed as canary after recovery "
                                    f"{recovery.recovery_id} failed "
                                    f"(weight={self._cfg.shim_router_canary_initial_weight})",
                                    {"recovery_id": healed.recovery_id, "original_recovery_id": recovery.recovery_id},
                                )
                            else:
                                detail = (
                                    " (cross-source borrow held for approval)"
                                    if healed is not None and healed.status == RecoveryStatus.PENDING_APPROVAL
                                    else " (cross-source heal did not resolve it)"
                                    if self._cfg.correlation_auto_heal
                                    else ""
                                )
                                await self._emit(
                                    "recovery_failed",
                                    f"recovery {recovery.recovery_id} status={recovery.status.value}; "
                                    f"canary NOT deployed{detail}",
                                    {"recovery_id": recovery.recovery_id, "drift_event_id": drift.batch_id},
                                )
                    else:
                        # ── Original pause/resume path ────────────────
                        self.pause(reason=f"drift {drift.drift_type}/{drift.severity}")
                        recovery = await self._plan_recovery(drift, batch)

                        if recovery.status == RecoveryStatus.DEPLOYED:
                            # BUG-344: batch.rows already went through the standing shims
                            # above; only the new one is owed.
                            healed = batch.rows
                            if recovery.shim is not None:
                                healed, _ = await self._loop.apply_new_shim_async(
                                    batch.source_id, recovery.shim.shim_code, batch.rows)
                            batch.rows = healed
                            batch.columns = list(healed[0].keys()) if healed else batch.columns
                            await self._execute_persist(batch)
                            await self._knowledge_update(
                                batch, drift, recovery, batch_healed=True
                            )
                            await persist_recovery_row(batch, drift, recovery)
                            self.resume()
                        else:
                            await self._knowledge_update(batch, drift, recovery)
                            healed = await self._persist_and_maybe_cross_heal(batch, drift, recovery)
                            if healed is not None and healed.status == RecoveryStatus.DEPLOYED and healed.shim:
                                applied, _ = await self._loop.apply_new_shim_async(
                                    batch.source_id, healed.shim.shim_code, batch.rows)
                                batch.rows = applied
                                batch.columns = list(applied[0].keys()) if applied else batch.columns
                                await self._execute_persist(batch)
                                await self._reregister_detector_baseline(batch)
                                self._register_martingale_baseline(batch)
                                await self._emit(
                                    "cross_source_healed",
                                    f"borrowed shim resolved recovery {recovery.recovery_id} after it "
                                    f"failed; resuming",
                                    {"recovery_id": healed.recovery_id, "original_recovery_id": recovery.recovery_id},
                                )
                                self.resume()
                            else:
                                detail = (
                                    " (cross-source borrow held for approval)"
                                    if healed is not None and healed.status == RecoveryStatus.PENDING_APPROVAL
                                    else " (cross-source heal did not resolve it)"
                                    if self._cfg.correlation_auto_heal
                                    else ""
                                )
                                await self._emit(
                                    "recovery_failed",
                                    f"recovery {recovery.recovery_id} status={recovery.status.value}; "
                                    f"consumer remains paused{detail}",
                                    {"recovery_id": recovery.recovery_id, "drift_event_id": drift.batch_id},
                                )
                                # BUG-267: this parked on _stop_signal, so POST
                                # /uasr/mapek/resume set _paused, reported success, and
                                # nothing consumed again until a restart. Stay paused and
                                # go back to the pause-gate; on resume the uncommitted
                                # batch is re-read (through whatever was fixed meanwhile).
                                self._needs_rewind = True
                                continue
                else:
                    # ── Execute (happy path) ───────────────────────────
                    await self._execute_persist(batch)
                    await self._knowledge_update(batch, drift, None)

                await self._commit_offsets()
                self._processed += 1
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("MAPE-K worker crashed")
            raise

    # ── Monitor ───────────────────────────────────────────────────────

    async def _monitor_pull_batch(self) -> Optional[BatchPayload]:
        """Poll Kafka for ``batch_size`` events or until ``batch_window_seconds`` elapses."""
        rows: List[Dict[str, Any]] = []
        deadline = time.monotonic() + self._cfg.batch_window_seconds

        while len(rows) < self._cfg.batch_size and time.monotonic() < deadline:
            remaining_ms = max(50, int((deadline - time.monotonic()) * 1000))
            try:
                msg_pack = await self._consumer.getmany(
                    timeout_ms=remaining_ms,
                    max_records=self._cfg.batch_size - len(rows),
                )
            except Exception as exc:
                # Keep what this window already collected: those offsets have advanced,
                # so dropping the rows here would lose them on the next commit.
                logger.warning("Kafka getmany failed: %s", exc)
                break

            for tp_msgs in msg_pack.values():
                for m in tp_msgs:
                    if isinstance(m.value, dict):
                        rows.append(m.value)

        if not rows:
            return None

        cols = sorted({k for r in rows for k in r.keys()})
        return BatchPayload(
            source_id=self._cfg.source_id,
            batch_id=uuid.uuid4().hex[:12],
            columns=cols,
            rows=rows,
            schema_snapshot=infer_schema_snapshot(rows, cols),
        )

    async def _commit_offsets(self) -> None:
        try:
            await self._consumer.commit()
        except Exception as exc:
            logger.warning("Kafka commit failed: %s", exc)

    # ── Analyze ───────────────────────────────────────────────────────

    def _analyze_detect_drift(self, batch: BatchPayload) -> DriftDetectionResult:
        """Run the configured drift detector.

        Sprint S18.1 dispatch: when ``cfg.use_martingale_detector`` is
        True, the Wasserstein-Martingale detector runs alongside the
        classical IQR/KL detector and FAILS-OPEN to it on any column
        without a registered baseline. This way:

        * If a martingale alarm fires (provable α false-positive bound),
          we report it as the primary drift signal — the operator gets
          a mathematically-guaranteed-real drift.
        * If no martingale alarm but the classical detector fires
          (schema drift, large KL, semantic shift), we still report
          it. The classical signals catch things the martingale
          doesn't (schema additions, embedding cosine).

        Default OFF — `cfg.use_martingale_detector=False` skips the
        martingale path entirely and the function reduces to the
        pre-S18.1 single-line `self._detector.detect(batch)`.
        """
        if self._cfg.use_martingale_detector and self._martingale is not None:
            martingale_result = self._analyze_martingale(batch)
            if martingale_result is not None and martingale_result.drift_detected:
                return martingale_result
        return self._detector.detect(batch)

    def _analyze_martingale(
        self, batch: BatchPayload,
    ) -> Optional[DriftDetectionResult]:
        """Per-column Wasserstein-Martingale update; build the same
        ``DriftDetectionResult`` shape the classical detector returns.

        Returns None when no column in this batch has a registered
        baseline (martingale can't fire) — caller falls through to
        the classical detector. Returns a result with ``drift_detected
        = True`` only when at least one column's martingale crossed
        the Azuma-Hoeffding bound.
        """
        assert self._martingale is not None
        alarms: List[str] = []
        max_distance: float = 0.0
        col_samples = _numeric_column_samples(batch)
        for col, samples in col_samples.items():
            try:
                fired = self._martingale.update(batch.source_id, col, samples)
            except Exception as exc:
                logger.warning("martingale update failed for col=%s: %s", col, exc)
                continue
            diag = self._martingale.diagnostics(batch.source_id, col)
            if diag.get("last_distance") is not None:
                max_distance = max(max_distance, float(diag["last_distance"]))
            if fired:
                alarms.append(col)

        if not alarms:
            return None

        severity = (
            DriftSeverity.HIGH
            if self._cfg.martingale_alarm_severity_high
            else DriftSeverity.MEDIUM
        )
        # Populate col_stats for every alarmed column so the actuator's
        # deterministic rescale-detection (actuator_agent.py's
        # _statistical_shim) can fire on a martingale-caught unit-bug the
        # same way it already does for classical-detector drift. Without
        # this the martingale path always fell through to the vacuous
        # pass-through shim (see BUG-033).
        col_stats: Dict[str, Dict[str, float]] = {}
        for col in alarms:
            baseline_mean, baseline_std = self._martingale.baseline_stats(
                batch.source_id, col,
            )
            samples = col_samples.get(col)
            if baseline_mean is None or not samples:
                continue
            col_stats[col] = {
                "baseline_mean": baseline_mean,
                "batch_mean": sum(samples) / len(samples),
                "baseline_std": baseline_std,
            }
        return DriftDetectionResult(
            source_id=batch.source_id,
            batch_id=batch.batch_id,
            drift_detected=True,
            drift_type=DriftType.STATISTICAL,
            severity=severity,
            affected_columns=alarms,
            kl_divergence=None,
            drift_vector={
                "detector": "wasserstein_martingale",
                "alpha": self._cfg.martingale_alpha,
                "alarms": alarms,
                # Mirrors the classical detector's drift_vector shape
                # (drift_detector.py always sets this key) — the actuator's
                # _statistical_shim reads drift_vector["affected_columns"],
                # not the top-level DriftDetectionResult.affected_columns
                # field, to decide which columns to heal.
                "affected_columns": alarms,
                "max_wasserstein_1": max_distance,
                "col_stats": col_stats,
            },
            details=(
                f"Wasserstein-Martingale alarm on columns {alarms!r} "
                f"(α={self._cfg.martingale_alpha}, max W₁={max_distance:.4f})"
            ),
        )

    async def _reregister_detector_baseline(self, batch: BatchPayload) -> None:
        """BUG-065/BUG-066: re-baseline the classical detector off-loop.

        register_baseline() round-trips through StateStore.load()/save(),
        which under RedisStateStore is a synchronous, blocking redis-py
        call (see state_store.py) -- every other call to detect/
        register_baseline/baseline_distance/has_baseline in this file and
        in service.py's HTTP handlers wraps it in asyncio.to_thread for
        exactly that reason. These two re-baseline call sites (the
        cross-source-heal branch and _knowledge_update) used to call it
        directly on the event loop instead, stalling the whole single-
        uvicorn-worker process -- every tenant's concurrent request --
        for the duration of the Redis round-trip.
        """
        dists = await asyncio.to_thread(self._detector._compute_distributions, batch)
        if dists:
            await asyncio.to_thread(self._detector.register_baseline, batch.source_id, dists)

    def _register_martingale_baseline(self, batch: BatchPayload) -> None:
        """DSR-009: re-baseline the martingale channel alongside the
        classical detector's ``register_baseline`` call.

        Before this fix, nothing anywhere called
        ``self._martingale.register_baseline`` — even with
        ``use_martingale_detector=True``, the channel was a permanent
        no-op (``update()`` fails open with no baseline registered; see
        ``ConformalMartingaleRegistry.update``/
        ``WassersteinMartingaleDetector.update``'s doc). This mirrors the
        classical detector's re-baseline call sites (``_knowledge_update``,
        the cross-source-heal path) so the martingale channel tracks the
        same "known-good" reference the classical detector does.
        """
        if self._martingale is None:
            return
        samples = _numeric_column_samples(batch)
        if samples:
            self._martingale.register_baseline(batch.source_id, samples)

    def _should_pause(self, drift: DriftDetectionResult) -> bool:
        if not drift.drift_detected or drift.severity is None:
            return False
        order = [DriftSeverity.LOW, DriftSeverity.MEDIUM, DriftSeverity.HIGH, DriftSeverity.CRITICAL]
        return order.index(drift.severity) >= order.index(self._cfg.pause_on_severity)

    # ── Plan ──────────────────────────────────────────────────────────

    async def _plan_recovery(
        self,
        drift: DriftDetectionResult,
        batch: BatchPayload,
    ) -> RecoveryLoopResult:
        await self._emit(
            "plan",
            f"invoking LLM recovery for {drift.drift_type} drift on {drift.affected_columns}",
            {"batch_id": batch.batch_id},
        )
        if self._repair_scheduler is not None:
            # Submit through the global scheduler: bounded concurrency + severity
            # priority across all co-resident pipelines. ``submit`` awaits the
            # same coroutine, so the result/exception contract is unchanged.
            return await self._repair_scheduler.submit(
                batch.source_id,
                drift.severity,
                lambda: self._loop.run(drift, batch),
            )
        return await self._loop.run(drift, batch)

    # ── Execute ───────────────────────────────────────────────────────

    async def _execute_persist(self, batch: BatchPayload) -> None:
        """Atomic write: rows → Parquet temp file → DuckDB INSERT inside a txn."""
        path = await asyncio.to_thread(self._write_parquet, batch)
        await asyncio.to_thread(self._write_duckdb_atomic, path)
        await self._emit(
            "execute",
            f"persisted {len(batch.rows)} rows → {self._cfg.table_name}",
            {"parquet_path": path, "row_count": len(batch.rows)},
        )

    def _write_parquet(self, batch: BatchPayload) -> str:
        import pyarrow as pa
        import pyarrow.parquet as pq

        table = pa.Table.from_pylist(batch.rows)

        # Write to a temp file in the same dir, then atomic rename — readers
        # of the directory never see a half-written file.
        target_dir = Path(self._cfg.parquet_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        final = target_dir / f"{batch.source_id}-{batch.batch_id}.parquet"
        with tempfile.NamedTemporaryFile(
            dir=str(target_dir), suffix=".parquet.tmp", delete=False
        ) as tmp:
            tmp_path = tmp.name
        pq.write_table(table, tmp_path, compression="snappy")
        os.replace(tmp_path, final)  # atomic on POSIX & Windows
        return str(final)

    def _write_duckdb_atomic(self, parquet_path: str) -> None:
        con = self._duckdb_con
        # BUG-068: use the one shared quoter (security.md) instead of hand-
        # rolled f'"{tbl}"' interpolation -- quote_identifier doubles any
        # embedded quote and rejects a NUL byte, neither of which the local
        # f-string did. table_name only ever takes the hardcoded default
        # today so there was no live exploit, but the escaping was wrong the
        # moment it becomes configurable.
        tbl = quote_identifier(self._cfg.table_name)
        # Multi-pipeline correctness: DuckDB uses optimistic concurrency
        # control, so running ``CREATE TABLE IF NOT EXISTS`` on *every* batch
        # reopens a catalog write-write conflict window each time multiple
        # workers share one DuckDB file — and a losing worker's transaction
        # aborts, silently dropping the batch (~3% loss measured at 4–16
        # concurrent writers). Concurrent INSERTs into an *existing* table do
        # not conflict. So we create the table at most once per process
        # (``_table_ready``), then INSERT-only, and retry with a small jittered
        # backoff if the first-batch CREATE races another worker.
        # Retry budget is generous because a write-write conflict is transient
        # (another worker committed first) and losing a batch is a correctness
        # failure, not just a latency hit. Exponential backoff capped at ~50ms
        # keeps tail latency bounded even under heavy multi-pipeline contention.
        max_attempts = 12
        for attempt in range(max_attempts):
            con.execute("BEGIN TRANSACTION")
            try:
                # Always issue the idempotent CREATE IF NOT EXISTS. Each retry
                # runs in a fresh transaction whose snapshot sees any table a
                # peer has already committed, so the CREATE is a cheap no-op —
                # but issuing it unconditionally guarantees the table is visible
                # to *this* connection before the INSERT, even on the first
                # attempt of a worker that lost the CREATE race.
                con.execute(
                    f"CREATE TABLE IF NOT EXISTS {tbl} AS "
                    f"SELECT * FROM read_parquet(?) WHERE 1=0",
                    [parquet_path],
                )
                con.execute(
                    f"INSERT INTO {tbl} BY NAME SELECT * FROM read_parquet(?)",
                    [parquet_path],
                )
                con.execute("COMMIT")
                self._table_ready = True
                return
            except Exception as exc:
                try:
                    con.execute("ROLLBACK")
                except Exception:  # pragma: no cover — rollback on dead txn
                    pass
                # Two transient, retryable races under concurrent writers:
                #  • "conflict"        — write-write conflict on concurrent
                #    catalog CREATE; a peer committed the table first.
                #  • "does not exist"  — this txn's snapshot predates the peer's
                #    committed CREATE; a fresh retry snapshot will see it.
                # Never latch _table_ready on failure — only a successful commit
                # proves the table is visible to this connection. Any other
                # error is a real failure and propagates.
                msg = str(exc).lower()
                retryable = "conflict" in msg or "does not exist" in msg
                if retryable and attempt < max_attempts - 1:
                    backoff = min(0.05, 0.002 * (2 ** attempt))
                    time.sleep(backoff + random.random() * 0.002)
                    continue
                raise

    # ── Knowledge ─────────────────────────────────────────────────────

    async def _analyze_numeric_semantics(
        self, batch: BatchPayload, drift: DriftDetectionResult,
    ) -> None:
        """Phase-1b numeric semantic channel — INFERENCE ONLY.

        For each numeric column: if a per-source baseline exists, analyze it and
        emit a numeric-drift signal (plus an un-applied heal *proposal* for
        detected unit/scale errors). Otherwise accumulate healthy-batch samples
        (only when the primary detector saw no drift) and fit a baseline once
        ``numeric_baseline_batches`` have been collected.

        This never mutates ``batch`` and never feeds the pause/recovery decision.
        The proposal it emits is for an operator/downstream gate to act on, not
        for this worker to apply.
        """
        analyzer = self._numeric_analyzer
        if analyzer is None:
            return
        columns = numeric_columns_from_rows(batch.rows)
        for col_name, values in columns.items():
            key = f"{batch.source_id}:{col_name}"
            if analyzer.has_baseline(key):
                # Phase-2 — run the verified auto-heal gate on the RAW column.
                # Runs on every batch (not only drifted ones) so a committed
                # transform's two-sided revert check sees healthy batches too.
                if self._numeric_healer is not None:
                    await self._auto_heal_column(batch, col_name, values)
                sig = analyzer.analyze_column(values, key=key, column_name=col_name)
                if sig.drifted:
                    proposal = sig.proposal
                    payload: Dict[str, Any] = {
                        "batch_id": batch.batch_id,
                        "source_id": batch.source_id,
                        "column": col_name,
                        "tier": sig.tier,
                        "z_distance": round(sig.z_distance, 4),
                    }
                    if proposal is not None and proposal.transform != "none":
                        payload["proposed_transform"] = proposal.transform
                        payload["proposed_factor"] = proposal.factor
                        payload["confidence"] = round(proposal.confidence, 4)
                        msg = (
                            f"numeric drift on '{col_name}': proposed "
                            f"{proposal.transform} (conf={proposal.confidence:.2f}) "
                            f"— NOT applied"
                        )
                    else:
                        msg = (
                            f"numeric drift on '{col_name}': no inverse transform "
                            f"clears the gate (likely regime change) — alert only"
                        )
                    await self._emit("numeric_semantics", msg, payload)
            elif not drift.drift_detected:
                # Accumulate only demonstrably-healthy batches into the baseline.
                buf = self._numeric_healthy_buffer.setdefault(key, [])
                buf.append(list(values))
                if len(buf) >= self._cfg.numeric_baseline_batches:
                    analyzer.register_baseline(key, buf)
                    self._numeric_healthy_buffer.pop(key, None)
                    # Phase-2 — mirror the freshly-fit baseline into the healer
                    # so its gate has the same reference to score against.
                    if self._numeric_healer is not None:
                        bl = analyzer.get_baseline(key)
                        if bl is not None:
                            self._numeric_healer.load_baseline(
                                batch.source_id, col_name, bl,
                            )
                    await self._emit(
                        "numeric_semantics",
                        f"baseline registered for '{col_name}' "
                        f"({self._cfg.numeric_baseline_batches} healthy batches)",
                        {"source_id": batch.source_id, "column": col_name},
                    )

    async def _auto_heal_column(
        self, batch: BatchPayload, col_name: str, values: List[Any],
    ) -> None:
        """Phase-2 — advance the verified auto-heal gate for one column.

        Observes the RAW column, emits an audit event on any state transition
        (canary_open / commit / abort / revert), and — when the column is
        COMMITTED — writes the healed values back into ``batch.rows`` so the
        corrected data flows downstream. Only cells whose value coerces to float
        are rewritten; nulls and non-numeric cells are left untouched.
        """
        healer = self._numeric_healer
        if healer is None:
            return
        decision = healer.observe(batch.source_id, col_name, values)
        if decision.audit is not None:
            a = decision.audit
            await self._emit(
                "numeric_heal",
                f"{a.event} on '{col_name}': transform={a.transform} "
                f"factor={a.factor}",
                {
                    "batch_id": batch.batch_id,
                    "source_id": batch.source_id,
                    "column": col_name,
                    "event": a.event,
                    "transform": a.transform,
                    "factor": a.factor,
                    "state": decision.state.value,
                    "record_id": a.record_id,
                    "audit_record_hash": a.audit_record_hash,
                },
            )
        # Apply the committed transform to the batch in place.
        if decision.state is HealState.COMMITTED and decision.applied_factor != 1.0:
            factor = decision.applied_factor
            for row in batch.rows:
                if col_name not in row or row[col_name] is None:
                    continue
                try:
                    row[col_name] = float(row[col_name]) * factor
                except (TypeError, ValueError):
                    continue

    async def _persist_and_maybe_cross_heal(
        self,
        batch: BatchPayload,
        drift: DriftDetectionResult,
        recovery: RecoveryLoopResult,
    ) -> Optional[RecoveryLoopResult]:
        """Persist ``recovery`` (a FAILED attempt), then -- when
        cross-source auto-heal (candidate #5) is on -- try a correlated
        sibling's already-DEPLOYED shim against this batch before giving up.

        Requesting ``return_row=True`` from ``persist_recovery_row`` only
        when the feature is on keeps the default (off) path byte-for-byte
        identical to before this feature existed: one write, session closed
        out the same way. Returns the new, already-persisted
        ``RecoveryLoopResult`` on a successful borrow (DEPLOYED or
        PENDING_APPROVAL), or None when the feature is off, persistence
        itself failed, no correlated candidate existed, or the borrowed
        shim didn't validate against this batch -- callers must treat None
        as "stays FAILED, nothing changed."
        """
        persisted = await persist_recovery_row(
            batch, drift, recovery, return_row=self._cfg.correlation_auto_heal,
        )
        if persisted is None or not self._cfg.correlation_auto_heal:
            return None
        db, recovery_rec = persisted
        try:
            return await attempt_cross_source_heal(
                drift, batch, recovery_rec, db,
                self._metrics, self._loop, self._cfg.correlation_window_seconds,
            )
        finally:
            # Close explicitly rather than leaving it for GC: an async
            # generator's cleanup runs as a separately-scheduled task, not
            # synchronously when the reference drops, so the very next batch's
            # own persist_recovery_row() call can race it for the same SQLite
            # file and hit "database is locked" (reproduced while testing this
            # -- see tests/test_uasr_recovery_persistence.py). Postgres (prod)
            # tolerates a leaked connection far longer, but leaking one on
            # every cross-source-heal attempt still exhausts the pool
            # eventually; closing costs nothing since nothing else uses this
            # session after attempt_cross_source_heal returns.
            await db.close()

    async def _knowledge_update(
        self,
        batch: BatchPayload,
        drift: DriftDetectionResult,
        recovery: Optional[RecoveryLoopResult],
        batch_healed: bool = False,
    ) -> None:
        # Re-baseline ONLY when we are handed a confirmed post-shim batch
        # (``batch_healed=True``).  Two hazards this guards against:
        #
        #   1. Baseline poisoning — in the canary-deploy path the persisted
        #      ``batch`` is the *raw drifted* data (the shim runs at low weight
        #      in the router, not inline), so snapshotting it would register
        #      drift as the new normal and mask subsequent real drift.  The
        #      statistical baseline should advance when a shim is *promoted*
        #      from canary to primary, not at canary-deploy time.
        #   2. Channel clobbering — registering via the ``BatchPayload`` path
        #      recomputes and overwrites the schema and reference-embedding
        #      baselines every cycle (baseline creep).  We instead snapshot
        #      only the statistical distributions via the dict path, leaving
        #      the schema and semantic reference baselines intact.
        if (
            recovery is not None
            and recovery.status == RecoveryStatus.DEPLOYED
            and batch_healed
        ):
            await self._reregister_detector_baseline(batch)
            self._register_martingale_baseline(batch)

        # Feed the healing tracker so /uasr/metrics dashboards update.
        # Only emit on actual recovery cycles — happy-path batches without drift
        # don't have a "recovery event" to record (no shim, no latency).
        if recovery is not None:
            try:
                self._metrics.record_from_loop_result(batch.source_id, recovery, drift)
            except Exception as exc:
                logger.debug("Healing metrics record skipped: %s", exc)

    # ── Helpers ───────────────────────────────────────────────────────

    def _open_duckdb(self) -> Any:
        import duckdb
        Path(self._cfg.duckdb_path).parent.mkdir(parents=True, exist_ok=True)
        return duckdb.connect(self._cfg.duckdb_path)

    async def _emit(self, phase: str, message: str, payload: Dict[str, Any]) -> None:
        logger.info("[mapek:%s] %s | %s", phase, message, payload)
        if self._progress_cb:
            try:
                await self._progress_cb(phase, message, payload)
            except Exception as exc:
                logger.debug("progress_cb failed: %s", exc)


# ── CLI entry point ───────────────────────────────────────────────────

async def _main() -> None:
    """Stand-alone runner: ``python -m uasr.mapek_worker``."""
    logging.basicConfig(level=os.getenv("UASR_LOG_LEVEL", "INFO"))
    cfg = MAPEKConfig()
    worker = MAPEKWorker(cfg)
    await worker.start()
    # Wait on an Event that never fires — sleeps until SIGINT/cancel
    # without a periodic wakeup. The previous ``while True: sleep(3600)``
    # would wake every hour even when nothing changed (Ruff ASYNC110).
    stop = asyncio.Event()
    try:
        await stop.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await worker.stop()


if __name__ == "__main__":
    asyncio.run(_main())
