"""
Streaming Engine
=================
The main runtime loop for a streaming pipeline:

  Source → Heal (UASR, ADR-002) → [Transform] → Window Processor → Sinks
                 ↘ quarantine table
                ↕
          State Manager (checkpoint / recovery)

Features:
  - Async micro-batch loop (configurable batch size & interval)
  - Pluggable source / sink adapters
  - Event-time windowing with watermark tracking
  - Automatic checkpointing and recovery from latest checkpoint
  - Live metrics broadcast via SSE sink
  - Graceful start / pause / resume / stop lifecycle
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable, Deque, Dict, List, Optional, Set

from pipeline.proposals import approvals_used
from pipeline.streaming.backpressure import BackpressureManager, BackpressureStrategy
from pipeline.streaming.heal import MicroBatchHealer, QuarantineStore, StreamHealError
from pipeline.streaming.models import (
    LateDataPolicy,
    StreamEvent,
    StreamMetrics,
    StreamPipeline,
    StreamPipelineStatus,
    TransformType,
    WindowConfig,
)
from pipeline.streaming.path_confinement import (
    confine_database_sink,
    confine_file_sink,
    confine_file_watcher,
)
from pipeline.streaming.sinks.alert_sink import AlertSink
from pipeline.streaming.sinks.base import BaseSink
from pipeline.streaming.sinks.console_sink import ConsoleSink
from pipeline.streaming.sinks.database_sink import DatabaseSink
from pipeline.streaming.sinks.file_sink import FileSink
from pipeline.streaming.sinks.kafka_sink import KafkaSink
from pipeline.streaming.sinks.sse_sink import SSESink
from pipeline.streaming.sinks.webhook_sink import WebhookSink
from pipeline.streaming.sources.base import BaseSource
from pipeline.streaming.sources.file_watcher import FileWatcherSource
from pipeline.streaming.sources.kafka_source import KafkaSource
from pipeline.streaming.sources.simulated import SimulatedSource
from pipeline.streaming.sources.websocket_source import WebSocketSource
from pipeline.streaming.state_manager import StateManager
from pipeline.streaming.window_processor import WindowProcessor
from shared.error_handler import sanitize_error
from shared.exceptions import ConflictError
from shared.streaming_manager import TOPIC_PIPELINE, streaming_manager

logger = logging.getLogger("aura.streaming.engine")

# BUG-569: a source or sink that fails on this many ticks in a row, with no
# success in between, fails the pipeline instead of leaving it DEGRADED.
# Counted per tick, not per window: one micro-batch can close dozens of windows
# (one per key), and a single transient sink hiccup must not fail the pipeline.
_MAX_CONSECUTIVE_ERRORS = 10
# BUG-569: a failing component must be clean on this many ticks in a row before
# DEGRADED returns to RUNNING. Without it an intermittent failure (one poison
# window among good ones) flipped the status, and re-published STREAM_DEGRADED
# to every webhook, on every window close.
_RECOVERY_TICKS = 3
# Component errors can now arrive every tick; keep only the most recent ones.
_MAX_RECORDED_ERRORS = 50
_ACTIVE = (StreamPipelineStatus.RUNNING, StreamPipelineStatus.DEGRADED)
# ADR-002 phase 2b: a source with no baseline registers one from its first rows. One
# micro-batch can be a handful of events, too few to describe the source, so the
# first rows are gathered (held, not emitted) until there are this many or this
# much time has passed, then registered and released unchanged.
_BASELINE_MIN_EVENTS = 200
_BASELINE_MAX_WAIT_SECONDS = 10.0
# The stop/failure sweep retries its quarantine write this many times before it keeps
# the events in memory and withholds the checkpoint (ADR-002: never dropped).
_SWEEP_ATTEMPTS = 3
_SWEEP_BACKOFF_SECONDS = 0.1


# ────────────────────────────────────────────────────────────────────
# Factory helpers
# ────────────────────────────────────────────────────────────────────

def _create_source(pipeline: StreamPipeline) -> BaseSource:
    src = pipeline.source
    cfg = src.config
    if src.type.value == "simulated":
        return SimulatedSource(cfg)
    if src.type.value == "file_watcher":
        # BUG-277: never the directory the request names -- see path_confinement.py.
        return FileWatcherSource(confine_file_watcher(cfg, pipeline.tenant_id))
    if src.type.value == "kafka":
        return KafkaSource(cfg)
    if src.type.value == "websocket":
        return WebSocketSource(cfg)
    raise ValueError(f"Unsupported source type: {src.type}")


def _create_sink(sink_def, pipeline: StreamPipeline) -> BaseSink:
    t = sink_def.type.value
    cfg = sink_def.config
    if t == "sse":
        return SSESink(cfg)
    if t == "console":
        return ConsoleSink(cfg)
    # BUG-278 / BUG-283: output paths are confined to the pipeline tenant's own
    # streaming-output directory -- see path_confinement.py.
    if t == "database":
        return DatabaseSink(confine_database_sink(cfg, pipeline.tenant_id, pipeline.id))
    if t == "file":
        return FileSink(confine_file_sink(cfg, pipeline.tenant_id, pipeline.id))
    if t == "alert":
        return AlertSink(cfg)
    if t == "kafka":
        return KafkaSink(cfg)
    if t == "webhook":
        return WebhookSink(cfg)
    raise ValueError(f"Unsupported sink type: {t}")


def _create_healer(pipeline: StreamPipeline) -> MicroBatchHealer:
    return MicroBatchHealer(pipeline)


# ────────────────────────────────────────────────────────────────────
# Transform applicator
# ────────────────────────────────────────────────────────────────────

def _apply_transforms(event: StreamEvent, transforms) -> Optional[StreamEvent]:
    """Apply a chain of transforms to a single event. Returns None if filtered."""
    for t in transforms:
        if t.type == TransformType.FILTER:
            # config: {"field": "status", "operator": "==", "value": "active"}
            field = t.config.get("field")
            op = t.config.get("operator", "==")
            value = t.config.get("value")
            actual = event.data.get(field)
            if op == "==" and actual != value:
                return None
            if op == "!=" and actual == value:
                return None
            if op in (">", "<", ">=", "<="):
                # BUG-409: float() on a non-numeric event value raised out of the run
                # loop and killed the pipeline; such an event simply does not match.
                try:
                    lhs, rhs = float(actual), float(value)
                except (TypeError, ValueError):
                    return None
                if not {">": lhs > rhs, "<": lhs < rhs, ">=": lhs >= rhs, "<=": lhs <= rhs}[op]:
                    return None
            if op == "in" and actual not in (value if isinstance(value, list) else [value]):
                return None

        elif t.type == TransformType.MAP:
            # config: {"mappings": {"new_field": "old_field", ...}, "drop": ["field_to_remove"]}
            mappings = t.config.get("mappings", {})
            for new_key, old_key in mappings.items():
                if old_key in event.data:
                    event.data[new_key] = event.data[old_key]
            for drop_field in t.config.get("drop", []):
                event.data.pop(drop_field, None)

        elif t.type == TransformType.KEY_BY:
            # config: {"field": "region"}
            field = t.config.get("field")
            if field and field in event.data:
                event.key = str(event.data[field])

    return event


# ────────────────────────────────────────────────────────────────────
# Streaming Engine
# ────────────────────────────────────────────────────────────────────

class StreamingEngine:
    """
    Runs a single streaming pipeline.

    Usage:
        engine = StreamingEngine(pipeline)
        await engine.start()     # begins micro-batch loop
        await engine.stop()      # graceful shutdown
        metrics = engine.metrics # real-time stats
    """

    def __init__(
        self,
        pipeline: StreamPipeline,
        batch_size: int = 100,
        tick_interval: float = 0.5,
        backpressure_buffer: int = 10_000,
        backpressure_strategy: str = "block",
        # S20.1 opt-in primitive flags (default OFF; classical path
        # byte-identical to pre-S20.1 unless the operator opts in).
        use_pid_backpressure: bool = False,
        pid_target_utilization: float = 0.7,
        pid_kp: float = 0.5,
        pid_ki: float = 0.1,
        pid_kd: float = 0.05,
        pid_max_sleep_seconds: float = 1.0,
        use_composite_watermark_tracker: bool = False,
        upstream_ids: Optional[List[str]] = None,
        use_dataflow_triggers: bool = False,
        late_data_policy_callable: Optional[Callable[..., Any]] = None,
        use_barrier_alignment: bool = False,
        barrier_interval_seconds: float = 30.0,
    ):
        self.pipeline = pipeline
        self.batch_size = batch_size
        self.tick_interval = tick_interval

        # Components
        self._source: Optional[BaseSource] = None
        self._sinks: List[BaseSink] = []
        self._window_proc: Optional[WindowProcessor] = None
        self._state_mgr: Optional[StateManager] = None
        self._backpressure: Optional[BackpressureManager] = None

        # Backpressure config
        self._bp_buffer_size = backpressure_buffer
        self._bp_strategy = BackpressureStrategy(backpressure_strategy)

        # S20.1 primitive config (threaded through to constructors at
        # start() time so each primitive is lazy-constructed only when
        # opted in).
        self._use_pid = use_pid_backpressure
        self._pid_target_utilization = pid_target_utilization
        self._pid_kp, self._pid_ki, self._pid_kd = pid_kp, pid_ki, pid_kd
        self._pid_max_sleep = pid_max_sleep_seconds
        self._use_composite_watermark = use_composite_watermark_tracker
        self._upstream_ids = upstream_ids
        self._use_dataflow_triggers = use_dataflow_triggers
        self._late_policy_callable = late_data_policy_callable
        self._use_barrier_alignment = use_barrier_alignment
        self._barrier_interval = barrier_interval_seconds
        self._barrier_aligner: Optional[Any] = None
        self._barrier_id: int = 0
        self._last_barrier_emit_ts: float = 0.0

        # Runtime
        self._task: Optional[asyncio.Task] = None
        self._ingest_task: Optional[asyncio.Task] = None
        self._paused = False
        # BUG-169: checked by both loops so one that absorbs a cancellation
        # still exits on its next iteration; see _cancel_loop_task.
        self._stopping = False
        self._released = False
        self._loop_stop_timeout = 5.0
        self._start_time: float = 0.0
        # BUG-569: consecutive fully-failed ticks per component ("source",
        # "sink[i]"). A component is present while it is unhealthy, i.e. until
        # it has been clean for _recovery_ticks ticks in a row (_clean_ticks).
        self._consecutive_errors: Dict[str, int] = {}
        self._clean_ticks: Dict[str, int] = {}
        # Ids of the proposed repairs (ADR-002 phase 2c) UASR last reported as pending. A
        # proposal leaves it when UASR reports it approved or rejected, which is with the next
        # micro-batch that needs it: a feed that went back to its old units never says.
        self._pending_proposals: Set[str] = set()
        self._max_consecutive_errors = _MAX_CONSECUTIVE_ERRORS
        self._recovery_ticks = _RECOVERY_TICKS

        # ADR-002 phase 2b heal step. _held is the micro-batch UASR has not yet
        # answered for: nothing in it reaches a transform or sink until it does, and
        # while it is held no new events are taken, so it stays one micro-batch big.
        self._healer: Optional[MicroBatchHealer] = None
        self._quarantine: Optional[QuarantineStore] = None
        self._held: List[StreamEvent] = []
        self._held_since: float = 0.0
        self._batch_seq = 0
        # The micro-batch's quarantine write, kept so a stop or failure sweep can wait
        # for it: cancelling the run loop does not stop the thread doing the write.
        self._quarantine_write: Optional[asyncio.Task] = None
        self._baseline_min_events = _BASELINE_MIN_EVENTS
        self._baseline_max_wait = _BASELINE_MAX_WAIT_SECONDS
        # Events the ingest loop has read from the source (offsets advanced) and not
        # yet put in the backpressure buffer. An engine attribute, not a local, so a
        # stop that cancels the put still finds them for its sweep; each one leaves
        # only once the buffer has taken (or refused) it.
        self._pending_put: Deque[StreamEvent] = deque()
        # Events the buffer refused (a dropping strategy, or a BLOCK timeout): never
        # checked, so they are quarantined as unchecked, never just counted.
        self._overflow: List[StreamEvent] = []
        # How many of the buffer's dropped_count are quarantined or held for the
        # sweep; a checkpoint never passes a drop that is not (_checkpoint).
        self._drops_accounted = 0

        # Metrics
        self._metrics = StreamMetrics(pipeline_id=pipeline.id)

    # ── Properties ────────────────────────────────────────────────

    @property
    def metrics(self) -> StreamMetrics:
        m = self._metrics
        m.status = StreamPipelineStatus(self.pipeline.status)
        if self._window_proc:
            m.watermark_position = self._window_proc.watermark
            m.active_windows = self._window_proc.active_window_count
            m.closed_windows = self._window_proc.closed_window_count
        if self._start_time > 0 and self.pipeline.status in _ACTIVE:
            m.uptime_seconds = round(time.time() - self._start_time, 1)
        if self._backpressure:
            bp_stats = self._backpressure.stats()
            m.backpressure = bp_stats
        if self._state_mgr and self._state_mgr.last_checkpoint_time > 0:
            m.last_checkpoint_at = datetime.fromtimestamp(
                self._state_mgr.last_checkpoint_time, tz=timezone.utc
            ).isoformat()
        return m

    def get_sse_sink(self) -> Optional[SSESink]:
        """Return the SSE sink instance if one is configured."""
        for s in self._sinks:
            if isinstance(s, SSESink):
                return s
        return None

    # ── Lifecycle ─────────────────────────────────────────────────

    async def start(self) -> None:
        """Start the streaming pipeline."""
        if self.pipeline.status in _ACTIVE:
            logger.warning("Pipeline %s already running", self.pipeline.id)
            return

        self.pipeline.status = StreamPipelineStatus.STARTING
        logger.info("Starting streaming pipeline: %s (%s)", self.pipeline.name, self.pipeline.id)

        try:
            # Create source adapter
            self._source = _create_source(self.pipeline)
            await self._source.start()

            self._healer = _create_healer(self.pipeline)
            self._quarantine = QuarantineStore(self.pipeline, run_id=f"{self.pipeline.id}:{uuid.uuid4().hex[:12]}")
            self._held = []
            self._pending_put = deque()
            self._overflow = []
            self._drops_accounted = 0

            # Create sink adapters
            self._sinks = [_create_sink(s, self.pipeline) for s in self.pipeline.sinks]
            for sink in self._sinks:
                await sink.start()

            # Create window processor
            agg_fields = []
            for t in self.pipeline.transforms:
                if t.type == TransformType.AGGREGATE:
                    agg_fields = t.config.get("fields", [])
                    break
            self._window_proc = WindowProcessor(
                config=self.pipeline.window,
                watermark_delay=float(self.pipeline.watermark_delay_seconds),
                aggregate_fields=agg_fields,
                # S20.1: thread through the dataflow flags. Default OFF
                # so existing pipelines see no behavioural change.
                use_composite_watermark_tracker=self._use_composite_watermark,
                upstream_ids=self._upstream_ids,
                use_dataflow_triggers=self._use_dataflow_triggers,
                late_data_policy_callable=self._late_policy_callable,
            )

            # State manager + recovery
            self._state_mgr = StateManager(self.pipeline.id)
            # BUG-088: load_latest_checkpoint() does synchronous file I/O
            # (list + read a JSON checkpoint file) -- blocks the single
            # shared event loop for every other tenant's concurrent request.
            checkpoint = await asyncio.to_thread(self._state_mgr.load_latest_checkpoint)
            if checkpoint:
                logger.info("Recovering from checkpoint: watermark=%.1f, windows=%d",
                            checkpoint.watermark, len(checkpoint.window_states))
                self._window_proc.restore_state(checkpoint.window_states, checkpoint.watermark)
                if self._source:
                    await self._source.commit_offsets(checkpoint.source_offsets)

            # Backpressure buffer — S20.1: opt-in PID controller. When
            # the flag is off the classical hi/lo-watermark strategy is
            # used; when on, the PID-derived sleep duration is consumed
            # in the ingest loop via compute_ingest_sleep_seconds.
            self._backpressure = BackpressureManager(
                max_buffer_size=self._bp_buffer_size,
                strategy=self._bp_strategy,
                use_pid_control=self._use_pid,
                pid_target_utilization=self._pid_target_utilization,
                pid_kp=self._pid_kp, pid_ki=self._pid_ki, pid_kd=self._pid_kd,
                # ADR-002: BLOCK waits for space instead of dropping after 5 s. While
                # UASR has not answered for a held micro-batch the run loop takes
                # nothing from the buffer, so a timed-out put dropped every further
                # event of an outage; waiting pauses the source instead.
                block_timeout=None,
            )

            # S20.1: lazy-construct BarrierAligner for snapshot-aligned
            # checkpointing. Single-source pipelines collapse to one
            # channel; multi-source topologies use upstream_ids.
            if self._use_barrier_alignment:
                from pipeline.streaming.barrier import BarrierAligner
                channels = self._upstream_ids or [self.pipeline.source.type.value]
                self._barrier_aligner = BarrierAligner(input_channels=list(channels))
                self._last_barrier_emit_ts = time.time()

            # Start main loop + ingest loop
            self.pipeline.status = StreamPipelineStatus.RUNNING
            self._start_time = time.time()
            self._paused = False
            self._stopping = False
            self._released = False
            self._ingest_task = asyncio.create_task(self._ingest_loop())
            self._task = asyncio.create_task(self._run_loop())
            logger.info("Pipeline %s is now RUNNING", self.pipeline.id)

        except Exception as e:
            # BUG-126: a source/sink that already opened a live resource
            # (DB connection, httpx client) before a later step in this
            # try block failed was left open forever -- status becomes
            # FAILED (not RUNNING), which makes a retry of start() legal,
            # and that retry constructs a brand-new engine that
            # unconditionally overwrites the caller's _engines[pipeline_id]
            # entry, permanently losing the only reference that could ever
            # close the leaked resource. Close whatever already started
            # before re-raising, mirroring stop()'s own close loop.
            for sink in self._sinks:
                try:
                    await sink.stop()
                except Exception as close_exc:
                    logger.error("Error closing sink during failed start cleanup: %s", close_exc)
            if self._source:
                try:
                    await self._source.stop()
                except Exception as close_exc:
                    logger.error("Error closing source during failed start cleanup: %s", close_exc)

            self.pipeline.status = StreamPipelineStatus.FAILED
            # BUG-127: str(e) on an arbitrary exception can leak internal
            # detail (DSNs, file paths, stack frames) into StreamMetrics.errors,
            # which GET /pipelines, /pipelines/{id} and /pipelines/{id}/metrics
            # return straight to the client -- sanitize before storing.
            self._metrics.errors.append(
                sanitize_error(e, context=f"streaming pipeline {self.pipeline.id} start")
            )
            raise

    async def stop(self) -> None:
        """Graceful shutdown: flush, checkpoint, close all."""
        # BUG-409: FAILED too. A run-loop failure used to leave the ingest task, source
        # and sinks running, and stop() then refused to do anything about it.
        failed = self.pipeline.status == StreamPipelineStatus.FAILED
        # BUG-569: and DEGRADED, which holds the same tasks, source and sinks as RUNNING.
        if self.pipeline.status not in (
            *_ACTIVE,
            StreamPipelineStatus.PAUSED,
        ) and not (failed and not self._released):
            return

        self.pipeline.status = StreamPipelineStatus.STOPPING
        self._stopping = True
        logger.info("Stopping pipeline %s ...", self.pipeline.id)

        await self._cancel_loop_task(self._ingest_task, "ingest loop")
        await self._cancel_loop_task(self._task, "processing loop")

        await self._quarantine_held("not checked: the pipeline stopped before UASR answered for it")
        if self._healer:
            await self._healer.aclose()

        # Flush backpressure buffer
        if self._backpressure:
            await self._backpressure.flush()

        # Final checkpoint
        await self._checkpoint()

        # Close sinks
        for sink in self._sinks:
            try:
                await sink.stop()
            except Exception as e:
                logger.error("Error stopping sink: %s", e)

        # Close source
        if self._source:
            try:
                await self._source.stop()
            except Exception as e:
                logger.error("Error stopping source: %s", e)

        self._released = True
        self.pipeline.status = StreamPipelineStatus.STOPPED
        logger.info("Pipeline %s stopped", self.pipeline.id)

    async def _cancel_loop_task(self, task: Optional[asyncio.Task], name: str) -> None:
        """Cancel a loop task and wait for it: bounded, re-cancelling as needed.

        BUG-169: `task.cancel(); await task` is unsafe. If the task absorbs the
        CancelledError and keeps looping -- which Python 3.11's asyncio.wait_for
        can do when a cancel races its inner future completing, and the loops
        call it every tick -- the await never returns and stop() hangs (it froze
        the 3.11 CI lane for 20 minutes). The old `except CancelledError: pass`
        around that await also could not tell "the task I awaited was cancelled"
        from "I was cancelled", so it swallowed a cancellation aimed at stop()
        itself. asyncio.wait() does neither: it never raises the awaited task's
        cancellation and it lets ours through."""
        if task is None:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._loop_stop_timeout
        while not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=min(0.5, max(deadline - loop.time(), 0.01)))
            if not task.done() and loop.time() >= deadline:
                logger.error(
                    "%s for %s did not stop within %.0fs; continuing shutdown",
                    name, self.pipeline.id, self._loop_stop_timeout,
                )
                return
        if not task.cancelled():
            task.exception()  # mark retrieved so asyncio does not warn about it

    async def _release_after_failure(self) -> None:
        """BUG-409: the run loop died. Stop ingesting and close the source and sinks,
        which otherwise kept running with nothing left to consume them or stop them."""
        self._stopping = True
        await self._cancel_loop_task(self._ingest_task, "ingest loop")
        await self._quarantine_held("not checked: the pipeline failed before UASR answered for it")
        if self._healer:
            await self._healer.aclose()
        for sink in self._sinks:
            try:
                await sink.stop()
            except Exception as exc:
                logger.error("Error stopping sink after failure: %s", exc)
        if self._source:
            try:
                await self._source.stop()
            except Exception as exc:
                logger.error("Error stopping source after failure: %s", exc)
        self._released = True

    def _refuse_if_failed(self, action: str) -> None:
        # BUG-569: a FAILED engine has finished its tasks and released its source
        # and sinks; pausing/resuming it reported PAUSED and then RUNNING/DEGRADED
        # for a pipeline that does nothing. Only stop() or a restart applies.
        if self.pipeline.status == StreamPipelineStatus.FAILED:
            raise ConflictError(f"Pipeline has failed and cannot be {action}; stop and restart it")

    async def pause(self) -> None:
        self._refuse_if_failed("paused")
        self._paused = True
        self.pipeline.status = StreamPipelineStatus.PAUSED
        logger.info("Pipeline %s paused", self.pipeline.id)

    async def resume(self) -> None:
        self._refuse_if_failed("resumed")
        self._paused = False
        # BUG-569: pausing does not fix a failing component; only its next success does.
        self.pipeline.status = (
            StreamPipelineStatus.DEGRADED if self._consecutive_errors else StreamPipelineStatus.RUNNING
        )
        logger.info("Pipeline %s resumed", self.pipeline.id)

    # ── Ingest Loop ────────────────────────────────────────────────

    async def _ingest_loop(self) -> None:
        """Read from source and push into backpressure buffer."""
        logger.info("Ingest loop started for %s", self.pipeline.id)
        last_tick = time.time()
        try:
            while not self._stopping:
                if self._paused or self._overflow:
                    # Refused events wait for the run loop to quarantine them; the
                    # source is not read meanwhile, which keeps them one batch big.
                    await asyncio.sleep(self.tick_interval)
                    continue
                try:
                    events = await self._source.read_batch(self.batch_size)
                except Exception as e:
                    # BUG-569: a read failure used to end this loop with only a log
                    # line, so nothing was read again and the status stayed RUNNING.
                    if await self._component_tick("source", [e], 0):
                        # The run loop sees _stopping, exits and releases the source
                        # and sinks. This task cannot: that would cancel itself.
                        self._stopping = True
                        return
                    await asyncio.sleep(self.tick_interval)
                    continue
                await self._component_tick("source", [], 1)
                if events:
                    self._pending_put.extend(events)
                    await self._buffer_pending()
                else:
                    await asyncio.sleep(self.tick_interval)

                # S20.1: PID throttle. Classical mode returns 0.0 so
                # this is a no-op; PID mode returns u(t) * max_sleep
                # to slow ingest when the buffer is overfull.
                now = time.time()
                dt = now - last_tick
                last_tick = now
                pid_sleep = self._backpressure.compute_ingest_sleep_seconds(
                    dt=dt, max_sleep_seconds=self._pid_max_sleep,
                )
                if pid_sleep > 0.0:
                    await asyncio.sleep(pid_sleep)
        except asyncio.CancelledError:
            logger.info("Ingest loop cancelled for %s", self.pipeline.id)
        except Exception as e:
            # BUG-569: ingest is over, so the pipeline can no longer be RUNNING.
            if self._stopping:
                logger.error("Ingest loop error for %s: %s", self.pipeline.id, e, exc_info=True)
                return
            self._record_error(e, "ingest loop")
            await self._mark_failed()
            self._stopping = True

    async def _buffer_pending(self) -> None:
        """Put the read-but-unbuffered events in the buffer, one at a time. Each stays
        in _pending_put until the buffer has taken (or refused) it: a put cancelled
        while it waits has not enqueued its event, so a stop's sweep finds every
        event either in the buffer or here, never in both or neither."""
        bp = self._backpressure
        while self._pending_put:
            accepted = await bp.put_one(self._pending_put[0])
            event = self._pending_put.popleft()
            if not accepted:
                self._overflow.append(event)
        bp.update_pressure_state()

    # ── Main Loop ─────────────────────────────────────────────────

    async def _run_loop(self) -> None:
        """Micro-batch loop: read → transform → window → sink."""
        logger.info("Engine loop started for %s", self.pipeline.id)
        tick_count = 0
        try:
            while not self._stopping:
                if self._paused:
                    await asyncio.sleep(self.tick_interval)
                    continue

                # 0. Events the buffer refused are quarantined as unchecked.
                if await self._quarantine_overflow():
                    await self._release_after_failure()
                    return

                # 1. Read a micro-batch from the backpressure buffer and heal it
                #    (ADR-002 phase 2b). Only what UASR returned goes on.
                events = await self._heal_step()
                if events is None:
                    await self._release_after_failure()
                    return

                if events:
                    # 2. Apply transforms
                    transformed: List[StreamEvent] = []
                    for ev in events:
                        result = _apply_transforms(ev, self.pipeline.transforms)
                        if result is not None:
                            transformed.append(result)

                    self._metrics.events_dropped += len(events) - len(transformed)

                    # 3. Window processing
                    all_fired = []
                    all_late = []
                    for ev in transformed:
                        fired, late = self._window_proc.process_event(ev)
                        all_fired.extend(fired)
                        all_late.extend(late)

                    self._metrics.events_late += len(all_late)

                    # BUG-569: sink write errors used to be only logged, so a lost
                    # window left the status RUNNING. They are collected per sink and
                    # judged once per tick (_component_tick), not once per window.
                    sink_errors: List[List[Exception]] = [[] for _ in self._sinks]
                    sink_writes = [0] * len(self._sinks)

                    # 4. Emit fired windows to sinks
                    for window in all_fired:
                        self._metrics.events_out += window.event_count
                        for i, sink in enumerate(self._sinks):
                            try:
                                await sink.emit_window(window, self.pipeline.id)
                            except Exception as e:
                                sink_errors[i].append(e)
                            else:
                                sink_writes[i] += 1

                    # 5. Emit late events to sinks (dead letter)
                    if self.pipeline.window.late_data_policy == LateDataPolicy.DEAD_LETTER:
                        for late_ev in all_late:
                            for i, sink in enumerate(self._sinks):
                                # Errors count, successes do not: most sinks ignore late
                                # events (BaseSink.emit_late_event is a no-op), and counting
                                # that as a good write reset the failure streak of a sink
                                # whose windows were all failing (BUG-569).
                                try:
                                    await sink.emit_late_event(late_ev, self.pipeline.id)
                                except Exception as exc:
                                    sink_errors[i].append(exc)

                    for i in range(len(self._sinks)):
                        if await self._component_tick(f"sink[{i}]", sink_errors[i], sink_writes[i]):
                            await self._release_after_failure()
                            return

                # 6. EPS calculation
                elapsed = time.time() - self._start_time
                if elapsed > 0:
                    self._metrics.events_per_second = round(
                        self._metrics.events_in / elapsed, 1
                    )

                # 7. Periodic checkpoint. S20.1: when barrier alignment
                # is enabled, gate the checkpoint on the BarrierAligner
                # reporting ALIGNED — the snapshot is then consistent
                # across all input channels per Chandy-Lamport. When
                # disabled, fall back to the classical wall-clock
                # interval check.
                if self._state_mgr:
                    if self._use_barrier_alignment and self._barrier_aligner is not None:
                        if self._should_emit_barrier():
                            aligned = self._inject_barrier()
                            if aligned:
                                await self._checkpoint()
                    elif self._state_mgr.should_checkpoint(
                        self.pipeline.checkpoint_interval_seconds
                    ):
                        await self._checkpoint()

                # 8. Broadcast metrics via SSE
                tick_count += 1
                if tick_count % 4 == 0:  # every 4 ticks (~2 sec)
                    await self._broadcast_metrics()

                await asyncio.sleep(self.tick_interval)

            # BUG-569: the ingest loop failed the pipeline and stopped; release here.
            if self.pipeline.status == StreamPipelineStatus.FAILED and not self._released:
                await self._release_after_failure()

        except asyncio.CancelledError:
            logger.info("Engine loop cancelled for %s", self.pipeline.id)
        except Exception as e:
            self._metrics.errors.append(
                sanitize_error(e, context=f"streaming pipeline {self.pipeline.id} run loop")
            )
            await self._mark_failed()
            await self._release_after_failure()

    # ── Heal step (ADR-002 phase 2b) ──────────────────────────────

    def _baseline_ready(self) -> bool:
        return (
            len(self._held) >= self._baseline_min_events
            or time.monotonic() - self._held_since >= self._baseline_max_wait
        )

    async def _heal_step(self) -> Optional[List[StreamEvent]]:
        """The events that may go on to transforms and sinks this tick, or None when
        this tick made the pipeline FAILED.

        Fail closed: a micro-batch UASR has not answered for stays in _held, is
        retried on the next tick, and never reaches a sink. Each unanswered tick is a
        failed tick of the "heal" component, so BUG-569's DEGRADED/FAILED judging
        applies unchanged; on FAILED (and on stop) the held events are quarantined
        as unchecked, never dropped."""
        gathering = self._healer.needs_baseline and self._held and not self._baseline_ready()
        if not self._held or gathering:
            want = self.batch_size
            if self._healer.needs_baseline:
                want = max(1, min(want, self._baseline_min_events - len(self._held)))
            fresh = await self._backpressure.get_batch(want)
            if fresh and not self._held:
                self._held_since = time.monotonic()
            self._held.extend(fresh)
        if not self._held or (self._healer.needs_baseline and not self._baseline_ready()):
            return []

        batch = self._held
        self._batch_seq += 1
        batch_id = f"{self._quarantine.run_id}:{self._batch_seq}"
        try:
            outcome = await self._healer.heal(batch)
            # Written before anything is released: a quarantined event that is in
            # neither the sink input nor the table would be lost. Shielded, so a stop
            # that cancels this loop leaves the write a task _quarantine_held can await
            # before it sweeps the same held batch (else rows were written twice).
            self._quarantine_write = asyncio.ensure_future(
                self._quarantine.write(batch_id, outcome.quarantined))
            await asyncio.shield(self._quarantine_write)
            self._quarantine_write = None
        except Exception as exc:
            self._quarantine_write = None
            self._metrics.events_held = len(self._held)
            if await self._component_tick("heal", [exc], 0):
                return None
            return []

        self._metrics.events_in += len(batch)
        self._metrics.events_quarantined += len(outcome.quarantined)
        self._metrics.heal_repairs += len(outcome.repairs)
        self._note_proposals(outcome)
        if outcome.quarantined or outcome.degraded:
            await self._heal_degraded(outcome, len(batch))
        else:
            await self._component_tick("heal", [], 1)
        # Released only now: a stop that cancels the awaits above would otherwise lose
        # the healed events, which are neither in _held nor yet in the window processor
        # (what the checkpoint covers). Still held, the stop sweep quarantines them,
        # skipping the rows the write above already did. No await follows until the run
        # loop has handed them to the window processor.
        self._held = []
        self._metrics.events_held = 0
        return outcome.events

    def _note_proposals(self, outcome) -> None:
        """A proposal is raised again by every micro-batch that supports it, so
        ``heal_proposals`` counts ids, not mentions: one UASR reports pending joins the set,
        one it reports in any other status (rejected, revoked, approved) leaves it."""
        for p in outcome.proposed_repairs:
            proposal_id = p.get("proposal_id") if isinstance(p, dict) else None
            if not proposal_id:
                continue
            if p.get("status") == "pending":
                self._pending_proposals.add(proposal_id)
            else:
                self._pending_proposals.discard(proposal_id)
        self._pending_proposals.difference_update(approvals_used(outcome.repairs))  # no longer awaiting a decision
        self._metrics.heal_proposals = len(self._pending_proposals)

    async def _heal_degraded(self, outcome, sent: int) -> None:
        """ADR-002: quarantined rows or a detection-only fault make the pipeline
        DEGRADED. The heal step answered, so this is not a failed tick: the streak
        toward FAILED restarts, and _recovery_ticks clean micro-batches in a row
        return the pipeline to RUNNING, as for any BUG-569 component."""
        alerts = sorted({str(a.get("type")) for a in outcome.alerts if isinstance(a, dict)})
        detail = f"{len(outcome.quarantined)} of {sent} events quarantined"
        if alerts:
            detail += f"; alerts: {', '.join(alerts)}"
        awaiting = sum(isinstance(p, dict) and p.get("status") == "pending" for p in outcome.proposed_repairs)
        if awaiting:
            detail += f"; {awaiting} proposed repair(s) await approval"
        self._record_error(StreamHealError(detail), "heal")
        self._clean_ticks.pop("heal", None)
        self._consecutive_errors["heal"] = 0
        if self.pipeline.status == StreamPipelineStatus.RUNNING:
            self.pipeline.status = StreamPipelineStatus.DEGRADED
            await self._publish_error("STREAM_DEGRADED")

    async def _quarantine_overflow(self) -> bool:
        """Quarantine the events the backpressure buffer refused: read from the source
        and never checked, so they may reach no sink, and dropping them would lose
        them (ADR-002: every row accounted for). Returns True when a failing write
        made the pipeline FAILED; until a write succeeds they stay in _overflow, the
        source is not read, and the checkpoint is withheld."""
        if not self._overflow:
            if "overflow" in self._consecutive_errors:
                self._component_clean("overflow")
            return False
        if self._quarantine is None:
            return False
        pending = list(self._overflow)
        self._batch_seq += 1
        batch_id = f"{self._quarantine.run_id}:overflow:{self._batch_seq}"
        reason = "not checked: the backpressure buffer was full and refused it"
        try:
            # Shielded and kept in _quarantine_write like the micro-batch's write, so a
            # stop's sweep waits for it; skip_written there leaves out what it wrote.
            self._quarantine_write = asyncio.ensure_future(
                self._quarantine.write(batch_id, [(ev, reason) for ev in pending], skip_written=True))
            written = await asyncio.shield(self._quarantine_write)
        except Exception as exc:
            self._quarantine_write = None
            return await self._component_tick("overflow", [exc], 0)
        self._quarantine_write = None
        self._metrics.events_quarantined += written
        swept = {id(ev) for ev in pending}
        self._overflow = [ev for ev in self._overflow if id(ev) not in swept]
        self._drops_accounted += len(pending)
        # Quarantined rows make the pipeline DEGRADED, as the heal step's do; clean
        # ticks with nothing refused bring it back (_component_clean).
        self._record_error(StreamHealError(
            f"{len(pending)} events quarantined unchecked: the backpressure buffer refused them"), "overflow")
        self._clean_ticks.pop("overflow", None)
        self._consecutive_errors["overflow"] = 0
        if self.pipeline.status == StreamPipelineStatus.RUNNING:
            self.pipeline.status = StreamPipelineStatus.DEGRADED
            await self._publish_error("STREAM_DEGRADED")
        return False

    async def _quarantine_held(self, reason: str) -> bool:
        """The events read from the source that no sink received and UASR never
        checked -- the held micro-batch and the backpressure buffer -- go to the
        quarantine table, so a stop or a failure loses none of them.

        Returns False when they could not be written: they are then kept in _held,
        reported, and the checkpoint is withheld (_checkpoint) so a restart re-reads
        them from the source, never dropped (ADR-002: every row accounted for)."""
        in_flight = self._quarantine_write
        if in_flight is not None:
            # A micro-batch's write, or a cancelled sweep's, may still be running in its
            # thread; the sweep's skip_written can only see a write that has finished.
            await asyncio.wait({in_flight})
            # Its events are still held (nothing released them), so the sweep below
            # covers them; only the rows it did write are counted here. A
            # failed write rolled back and is simply swept.
            if not in_flight.cancelled() and in_flight.exception() is None:
                self._metrics.events_quarantined += in_flight.result()
            self._quarantine_write = None
        # The events stay in _held until a write of them has succeeded. A stop can
        # cancel this sweep at any await below (it runs in the run loop after a
        # failure); events moved to a local list were then lost, stop()'s own sweep
        # found nothing, and the checkpoint went past them. Left in _held, stop()
        # sweeps them again -- skip_written and the per-file lock make that safe --
        # and _checkpoint withholds the offsets until then.
        # So does every other event read and not yet checked: those the buffer
        # refused, and those a cancelled put still had in hand (ingest is stopped).
        if self._overflow:
            self._held.extend(self._overflow)
            self._drops_accounted += len(self._overflow)
            self._overflow = []
        if self._pending_put:
            self._held.extend(self._pending_put)
            self._pending_put.clear()
        if self._backpressure:
            self._held.extend(self._backpressure.drain_nowait())
        self._metrics.events_held = len(self._held)
        if not self._held or self._quarantine is None:
            return True
        pending = list(self._held)
        batch = [(ev, reason) for ev in pending]
        batch_id = f"{self._quarantine.run_id}:unchecked"
        for attempt in range(_SWEEP_ATTEMPTS):
            try:
                # skip_written also makes a retry safe: a failed attempt rolled back.
                # Shielded and kept in _quarantine_write for the same reason as the
                # micro-batch's write: a cancelled sweep's thread still writes, and the
                # next sweep must wait for it and count what it wrote.
                self._quarantine_write = asyncio.ensure_future(
                    self._quarantine.write(batch_id, batch, skip_written=True))
                written = await asyncio.shield(self._quarantine_write)
            except Exception as exc:
                self._quarantine_write = None
                logger.error("Streaming pipeline %s: quarantine sweep attempt %d failed: %s",
                             self.pipeline.id, attempt + 1, exc, exc_info=True)
                if attempt + 1 < _SWEEP_ATTEMPTS:
                    await asyncio.sleep(_SWEEP_BACKOFF_SECONDS * 2 ** attempt)
                continue
            self._quarantine_write = None
            self._metrics.events_quarantined += written
            swept = {id(ev) for ev in pending}
            self._held = [ev for ev in self._held if id(ev) not in swept]
            self._metrics.events_held = len(self._held)
            return True
        self._metrics.events_held = len(pending)
        self._record_error(StreamHealError(
            f"{len(pending)} unchecked events could not be quarantined; kept in memory "
            "and the checkpoint is withheld"), "quarantine")
        logger.critical("Streaming pipeline %s: %d unchecked events could not be quarantined",
                        self.pipeline.id, len(pending))
        return False

    # ── Component health (BUG-569) ────────────────────────────────

    def _record_error(self, exc: BaseException, component: str, failed: int = 1, attempts: int = 1) -> None:
        # BUG-127: sanitized, because metrics.errors is returned to the client.
        message = sanitize_error(exc, context=f"streaming pipeline {self.pipeline.id} {component}")
        # One entry per tick, not per failed window, so one burst cannot flush the history.
        suffix = f" ({failed} of {attempts} writes failed)" if attempts > 1 else ""
        self._metrics.errors.append(f"{component}: {message}{suffix}")
        del self._metrics.errors[:-_MAX_RECORDED_ERRORS]

    async def _component_tick(self, component: str, errors: List[Exception], successes: int) -> bool:
        """Judge one tick of a source/sink: `errors` failed reads/writes and
        `successes` good ones. Returns True when this tick made the pipeline
        FAILED, so the caller stops.

        Only a tick on which everything failed counts toward FAILED. A partly
        failing tick (a poison window among good ones) keeps the pipeline
        DEGRADED but proves the component reachable, so it restarts that streak.
        Recovery to RUNNING needs _recovery_ticks clean ticks in a row."""
        if not errors:
            if successes:
                self._component_clean(component)
            return False
        self._record_error(errors[-1], component, failed=len(errors), attempts=len(errors) + successes)
        self._clean_ticks.pop(component, None)
        count = 0 if successes else self._consecutive_errors.get(component, 0) + 1
        self._consecutive_errors[component] = count
        if self.pipeline.status not in _ACTIVE:
            return False  # pausing or stopping: leave that status alone
        if count >= self._max_consecutive_errors:
            await self._mark_failed()
            return True
        if self.pipeline.status == StreamPipelineStatus.RUNNING:
            self.pipeline.status = StreamPipelineStatus.DEGRADED
            await self._publish_error("STREAM_DEGRADED")
        return False

    def _component_clean(self, component: str) -> None:
        if component not in self._consecutive_errors:
            return
        clean = self._clean_ticks.get(component, 0) + 1
        if clean < self._recovery_ticks:
            self._clean_ticks[component] = clean
            return
        del self._consecutive_errors[component]
        self._clean_ticks.pop(component, None)
        if not self._consecutive_errors and self.pipeline.status == StreamPipelineStatus.DEGRADED:
            self.pipeline.status = StreamPipelineStatus.RUNNING

    async def _mark_failed(self) -> None:
        self.pipeline.status = StreamPipelineStatus.FAILED
        await self._publish_error("STREAM_FAILED")

    async def _publish_error(self, code: str) -> None:
        # Once per status change, not once per failed read: the webhook dispatcher
        # turns every one of these into a pipeline.failed delivery.
        await streaming_manager.publish_error(
            TOPIC_PIPELINE,
            self.pipeline.id,
            self._metrics.errors[-1] if self._metrics.errors else code,
            code=code,
            workspace_id=self.pipeline.tenant_id,
        )

    # ── Internal helpers ──────────────────────────────────────────

    def _should_emit_barrier(self) -> bool:
        """S20.1: have we passed the barrier interval since the last
        barrier emit? The interval is configurable via
        `barrier_interval_seconds` constructor arg (default 30s).
        """
        return (time.time() - self._last_barrier_emit_ts) >= self._barrier_interval

    def _inject_barrier(self) -> bool:
        """S20.1: emit one logical barrier across all input channels by
        feeding `receive_barrier(channel, barrier_id)` for each known
        channel. Returns True when the aligner reports ALIGNED on the
        final channel — that's the signal to take a consistent
        snapshot per the Carbone-et-al-2015 ABS protocol.

        Single-source pipelines align in one call; multi-source
        topologies need every channel to deliver the barrier before
        ALIGNED fires.
        """
        if self._barrier_aligner is None:
            return False
        from pipeline.streaming.barrier import AlignmentEvent
        self._barrier_id += 1
        bid = self._barrier_id
        aligned = False
        for channel in self._barrier_aligner.channels:
            event = self._barrier_aligner.receive_barrier(channel, bid)
            if event == AlignmentEvent.ALIGNED:
                aligned = True
        self._last_barrier_emit_ts = time.time()
        return aligned

    async def _checkpoint(self) -> None:
        if not self._state_mgr or not self._window_proc:
            return
        if self._held:
            # Its source offsets would pass the held events UASR has not checked (an
            # outage holds them for up to ~10 ticks x the 30 s heal timeout); a crash
            # then lost them on restart. The next checkpoint after release covers them.
            return
        if self._overflow or (
            self._backpressure is not None
            and self._backpressure.dropped_count > self._drops_accounted
        ):
            # Likewise events the buffer refused: not on disk yet, or dropped without
            # being quarantined at all. The offsets must not pass them.
            return
        try:
            window_states = self._window_proc.get_state()
            offsets = self._source.get_offsets() if self._source else {}
            # BUG-088: create_checkpoint() writes a JSON file (write + os.
            # replace) then lists/sorts/deletes old checkpoint files on
            # disk -- every periodic checkpoint (default every 30s, per
            # pipeline) blocked the single shared event loop for the full
            # write/rotation duration, worse on a slow or network-mounted
            # checkpoint dir.
            await asyncio.to_thread(
                self._state_mgr.create_checkpoint,
                watermark=self._window_proc.watermark,
                window_states=window_states,
                source_offsets=offsets,
                metrics=self._metrics,
            )
        except Exception as e:
            logger.error("Checkpoint failed: %s", e)

    async def _broadcast_metrics(self) -> None:
        sse = self.get_sse_sink()
        if sse:
            try:
                m = self.metrics
                await sse.emit_metrics(m.model_dump())
            except Exception as exc:
                # SSE broadcast failures are expected when no clients
                # are subscribed or a client just disconnected. Log at
                # debug so chronic failures (broken sink, dead loop)
                # are still discoverable without flooding the log.
                logger.debug("metrics broadcast failed: %s", exc)
