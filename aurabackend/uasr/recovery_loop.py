"""
UASR Recovery Loop — Controller-Reflector-Actuator
=====================================================
Orchestrates the full self-healing cycle:

  1. Controller receives a drift detection result
  2. Reflector (DiagnosticReflectorAgent) diagnoses root cause
  3. Actuator (SynthesisActuatorAgent) generates a JIT shim
  4. Sandbox validates the shim against the drifted batch
  5. If validation passes (D_KL reduced to nominal), deploy to production stream

The loop supports configurable max iterations and automatic rollback.
"""
from __future__ import annotations

import ast
import asyncio
import concurrent.futures
import functools
import logging
import math
import time
import types
import uuid
from collections import Counter
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Set, Tuple

from agents.base import AgentContext

from .actuator_agent import (
    _RATE_MEAN_Z,
    SynthesisActuatorAgent,
    canonical_type,
    cast_losslessly,
    digits_lost,
    in_baseline_range,
    location_shift,
    prove_cast_values,
    prove_renames,
    prove_scale,
    reads_better_as_sent,
    restore_scaled,
)
from .drift_detector import _NO_DISTRIBUTION, _SIG_P, DriftDetector, _end_rows_p
from .models import (
    BatchPayload,
    DriftDetectionResult,
    DriftSeverity,
    DriftType,
    ProvenHealPlan,
    ProvenRepair,
    QuarantinedRow,
    RecoveryLoopResult,
    RecoveryMode,
    RecoveryStatus,
    ShimResult,
    StandingRepairs,
    set_transformed_rows,
)
from .number_text import decimal_places, may_be_single, why_not_cast
from .reflector_agent import DiagnosticReflectorAgent
from .repair_canary import Signature, repair_signature

logger = logging.getLogger("uasr.recovery_loop")

# ADR-002: null spikes, volume faults and duplicates are detected and alerted on, never
# repaired -- there is nothing in the data to put back.
_DETECTION_ONLY = {DriftType.NULL_RATE.value, DriftType.VOLUME.value, DriftType.DUPLICATE.value}
# Drift that, still present after the proven repairs, means the batch is not proven clean.
_BLOCKING = (DriftType.SCHEMA.value, DriftType.STATISTICAL.value, DriftType.SEMANTIC.value)
# BUG-577 (real-data lane): the past-range p-value an already-flagged batch's numeric
# columns must clear together to be returned (_unrepaired_value_drift; split over the
# columns tested, PR #806 review 5). Looser than the detector's 1e-6 on
# purpose: a batch that reaches the sandbox is not being asked whether to alarm, and
# holding a clean column there costs recall, never a false alarm or a wrong value.
_SANDBOX_P = 1e-3
# ...and how far past anything the baseline holds an unrepaired value may lie: the
# smallest unit factor the rescale stage knows (10^1).
_UNIT_STEP = 10.0


def _short(value: Any, limit: int = 80) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[:limit] + "..."


def _finer(value: Any, decimals: int) -> bool:
    """A number, as a number or as its text, with a fraction of more decimal places than ``decimals``."""
    ok, out = cast_losslessly(value, "float")
    return bool(ok and out is not None and not float(out).is_integer() and DriftDetector._decimal_places(out) > decimals)


def _changed_on_the_way(arrived: List[Any], places: Optional[int], used: Optional[int]) -> Optional[str]:
    """What shows that the numbers of a column whose type changed are no longer its own values, or None.

    ``places``: the decimal places the column has room for ("48.00" has two), ``used``: those its values needed so far
    (none, if all were whole). None if unknown.
    """
    finer = [v for v in arrived if places is not None and _finer(v, places)]
    if finer:
        return (f"{len(finer)} value(s) carry {'more digits' if places else 'a fraction'} (e.g. {_short(finer[0])}) "
                f"where the column records {f'{places} decimal place(s)' if places else 'whole numbers'}, "
                "so its values changed, not only their type")
    floats = [v for v in arrived if isinstance(v, float) and math.isfinite(v)]
    if may_be_single(floats, used):
        return (f"every value fits a 32-bit float, which rounds numbers of this size (e.g. "
                f"{_short(max(floats, key=abs))}), so digits may be missing")
    return None


def _precision(decimals: Optional[int]) -> str:
    return "full float digits" if decimals is None else f"{decimals} decimal place(s)"


def _finding_columns(vector: Dict[str, Any]) -> set:
    """Every column a drift finding names, whichever shape the finding has."""
    cols = set(vector.get("affected_columns") or [])
    cols.update(vector.get("added") or [], vector.get("removed") or [], vector.get("old_types") or {})
    return cols


def _alert(drift_type: str, vector: Dict[str, Any]) -> Dict[str, Any]:
    severity = vector.get("severity")
    return {
        "type": drift_type,
        "severity": getattr(severity, "value", severity),
        "affected_columns": list(vector.get("affected_columns") or []),
        "details": vector.get("details", ""),
    }


def _decided_factors(
    approved: Mapping[Signature, Dict[str, Any]], lapsed: Iterable[Signature], column: str, baseline: Optional[str],
) -> Tuple[Set[str], Set[str]]:
    """The unit factors of ``column`` a person's approval covers, and those whose approval has ended.

    An approval counts only against the baseline it was given for: against another one the same factor can restore
    another currency. It is compared here, with the baseline this proof uses, because whoever read the approvals may
    have read them before the baseline was replaced (another request, or another instance)."""
    mine = {param: approval["baseline"] for (kind, col, param), approval in approved.items()
            if kind == "rescale" and col == column}
    ended = {param for kind, col, param in lapsed if kind == "rescale" and col == column}
    in_force = {param for param, given_for in mine.items() if given_for == baseline}
    return in_force, ended | (mine.keys() - in_force)


MEAN_SHIFT_ALERT = "approval_mean_shift"


def _mean_shift(shifted: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """The warning on a batch whose repair rests on an approval alone. The approval waived the one test that tells a unit
    change from a rate near the factor, and this batch is where that test would have refused: a feed that has moved to
    a conversion rate looks exactly like this. The person answered the question, so the repair is applied (it says
    nothing of that: ``/uasr/ingest`` gives the same verdict and changes no row)."""
    return {
        "severity": "medium", "affected_columns": list(shifted),
        "details": "; ".join(
            f"the repair of column '{col}' rests on the approval of {proof['approval']['decided_by']}: the batch's mean is "
            f"{proof['mean_z']:.1f} standard errors from the baseline's" for col, proof in shifted.items()) + (
            f". Without an approval more than {_RATE_MEAN_Z:g} is refused, because a conversion rate does this too: "
            "revoke the approval if the feed is no longer in plain units of the same currency"),
    }


class RecoveryLoopConfig:
    """Configuration for the Controller-Reflector-Actuator loop."""

    def __init__(
        self,
        max_iterations: int = 3,
        kl_reduction_target: float = 0.5,
        sandbox_timeout_seconds: float = 30.0,
        auto_deploy: bool = True,
        # S18.1b: opt-in causal-RL shim selection. When True, the loop
        # collects all validated candidates across iterations and then
        # runs the CausalRLEvaluator to pick the winner by
        # counterfactual expected-improvement, rather than deploying
        # the first validated shim greedily.
        use_causal_rl_evaluator: bool = False,
        # S41: opt-in risk-tiered human-in-the-loop. When True, a validated
        # shim auto-deploys ONLY if it's a deterministic template fix at
        # low/medium severity (and mode is AUTO); everything else is held in
        # PENDING_APPROVAL for human approve/reject. Default False preserves
        # the pre-S41 greedy behavior, so existing call sites are unchanged.
        risk_tiered: bool = False,
        mode: RecoveryMode = RecoveryMode.AUTO,
        # Post-heal validation: after a shim auto-deploys, re-check the next
        # N batches for the SAME drift_type it was meant to fix. If it's
        # still firing after N batches, the shim reverts automatically
        # instead of staying silently permanent. 0 = off (pre-existing
        # behaviour: a deployed shim is never re-validated).
        post_heal_validation_batches: int = 0,
    ) -> None:
        self.max_iterations = max_iterations
        self.kl_reduction_target = kl_reduction_target
        self.sandbox_timeout_seconds = sandbox_timeout_seconds
        self.auto_deploy = auto_deploy
        self.use_causal_rl_evaluator = use_causal_rl_evaluator
        self.risk_tiered = risk_tiered
        self.mode = mode
        self.post_heal_validation_batches = post_heal_validation_batches


# ── Shim execution guard (BUG-258) ──────────────────────────────────────────
# Shim code is LLM-generated (or template-generated from LLM/column text) and is
# exec()'d inside this process, before any human has approved it. A restricted
# __builtins__ dict alone is not a boundary: the namespace used to hold the real
# `logging` module (logging.os / logging.sys -> files, env, processes), and any
# object's dunder attributes or a frame's f_globals lead back to full builtins.
# So the source is checked statically before it runs, and `logging` is replaced
# by a stand-in that can only log. This is defence in depth, not process
# isolation -- a shim still runs in-process.
# BUG-348: shims run on their own small pool. A thread stuck in a shim cannot be
# killed, and on the default executor each one permanently took a slot from every
# asyncio.to_thread call in the service (drift detection, Redis state, admission).
_SHIM_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="uasr-shim")

_FORBIDDEN_ATTR_PREFIXES = ("f_", "gi_", "cr_", "ag_", "tb_", "co_")
# BUG-343: str.format walks attributes named in a string built at runtime
# ("{0._" + "_globals_" + "_...}"), which the per-literal `__` check cannot see.
_FORBIDDEN_ATTRS = frozenset({"format", "format_map"})


def _forbidden_name(name: str) -> bool:
    return name.startswith("__") or name.startswith(_FORBIDDEN_ATTR_PREFIXES) or name in _FORBIDDEN_ATTRS


def _validate_shim_source(shim_code: str) -> None:
    """Raise ValueError if the shim uses anything that can reach outside its namespace."""
    try:
        tree = ast.parse(shim_code)
    except SyntaxError as exc:
        raise ValueError(f"Shim rejected: not valid Python ({exc.msg})") from exc
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name != "logging" for alias in node.names):
                raise ValueError("Shim rejected: only `import logging` is allowed")
        elif isinstance(node, ast.ImportFrom):
            raise ValueError("Shim rejected: `from ... import` is not allowed")
        elif isinstance(node, ast.Attribute) and _forbidden_name(node.attr):
            raise ValueError(f"Shim rejected: attribute `{node.attr}` is not allowed")
        elif isinstance(node, ast.Name) and _forbidden_name(node.id):
            raise ValueError(f"Shim rejected: name `{node.id}` is not allowed")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "__" in node.value \
                and not _is_docstring(tree, node):
            # "{0.__class__...}".format(x) reads dunder attributes without an Attribute node.
            raise ValueError("Shim rejected: string literals may not contain `__`")
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            raise ValueError("Shim rejected: global/nonlocal is not allowed")


def _is_docstring(tree: ast.AST, node: ast.Constant) -> bool:
    for owner in ast.walk(tree):
        if isinstance(owner, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = owner.body
            if body and isinstance(body[0], ast.Expr) and body[0].value is node:
                return True
    return False


def _shim_logging() -> Any:
    """A `logging` stand-in for shims: getLogger(name) -> an object that can only log."""
    def get_logger(name: str = "uasr.shim") -> Any:
        real = logging.getLogger(str(name))

        def _emit(level: int) -> Callable[..., None]:
            def emit(msg: Any, *args: Any, **_ignored: Any) -> None:
                real.log(level, msg, *args)
            return emit

        return types.SimpleNamespace(
            debug=_emit(logging.DEBUG), info=_emit(logging.INFO), warning=_emit(logging.WARNING),
            error=_emit(logging.ERROR), exception=_emit(logging.ERROR), critical=_emit(logging.CRITICAL),
        )

    return types.SimpleNamespace(getLogger=get_logger)


class RecoveryLoop:
    """
    Orchestrates the Controller-Reflector-Actuator pattern.

    Usage:
        loop = RecoveryLoop(detector, config)
        result = await loop.run(drift_result, original_batch)
    """

    def __init__(
        self,
        detector: DriftDetector,
        config: Optional[RecoveryLoopConfig] = None,
        on_shim_deployed: Optional[Callable] = None,
    ) -> None:
        self._detector = detector
        self._config = config or RecoveryLoopConfig()
        self._reflector = DiagnosticReflectorAgent()
        self._actuator = SynthesisActuatorAgent()
        self._on_shim_deployed = on_shim_deployed

        # Shim registry: source_id → [deployed shim codes]
        self._deployed_shims: Dict[str, List[str]] = {}
        self._hung_shims: set[str] = set()  # BUG-348: timed out on a live batch

        # Post-heal validation watch: source_id → {"drift_type", "batches_seen"}.
        # Populated by _deploy_shim when post_heal_validation_batches > 0;
        # consumed by check_post_deploy on each subsequent batch.
        self._post_deploy_watch: Dict[str, Dict[str, Any]] = {}

        # S18.1b: lazily construct the causal-RL evaluator only when
        # opted in. The drift_score_fn delegates to the detector's
        # KL divergence (or falls back to 1.0/0.0 binary for schema
        # drift where kl_divergence is None).
        self._evaluator = None
        if self._config.use_causal_rl_evaluator:
            from .causal_rl_evaluator import CausalRLEvaluator

            def _drift_score(rows: List[Dict[str, Any]]) -> float:
                batch = BatchPayload(
                    source_id="__eval__",
                    batch_id="__eval__",
                    rows=rows,
                )
                result = self._detector.detect(batch)
                if result.kl_divergence is not None:
                    return result.kl_divergence
                return 1.0 if result.drift_detected else 0.0

            self._evaluator = CausalRLEvaluator(drift_score_fn=_drift_score)

    # ────────────────────────────────────────────────────────────────
    # Main loop
    # ────────────────────────────────────────────────────────────────

    async def run(
        self,
        drift_result: DriftDetectionResult,
        original_batch: BatchPayload,
    ) -> RecoveryLoopResult:
        """Execute the full recovery cycle."""
        start_time = time.perf_counter()
        recovery_id = uuid.uuid4().hex[:16]

        loop_result = RecoveryLoopResult(
            drift_event_id=drift_result.batch_id,
            recovery_id=recovery_id,
            status=RecoveryStatus.DETECTED,
        )

        logger.info(
            "Recovery loop started: drift_event=%s, type=%s, severity=%s",
            drift_result.batch_id,
            drift_result.drift_type,
            drift_result.severity,
        )

        # S18.1b: when the evaluator is on, we collect all validated
        # candidates across iterations and defer deployment to the end.
        # When off, the greedy "first-validated wins" path is unchanged.
        validated_candidates: List[tuple] = []  # (shim, validation)

        for iteration in range(self._config.max_iterations):
            logger.info("Recovery iteration %d/%d", iteration + 1, self._config.max_iterations)

            # ── Step 1: Diagnose ────────────────────────────────────
            loop_result.status = RecoveryStatus.DIAGNOSING
            diagnosis = await self._diagnose(drift_result, iteration)

            if not diagnosis:
                loop_result.status = RecoveryStatus.FAILED
                logger.error("Diagnosis failed on iteration %d", iteration + 1)
                break

            loop_result.diagnosis = diagnosis

            # ── Step 2: Generate shim ───────────────────────────────
            loop_result.status = RecoveryStatus.GENERATING_SHIM
            shim = await self._generate_shim(drift_result, diagnosis, recovery_id)

            if not shim or not shim.shim_code:
                loop_result.status = RecoveryStatus.FAILED
                logger.error("Shim generation failed on iteration %d", iteration + 1)
                break

            # Drift-type routing: the actuator decided this drift must not
            # be auto-transformed (e.g. a severe location shift) and
            # produced a no-op audit shim instead of a real repair. Nothing
            # failed -- a human was asked. Skip validation (there is no
            # transform to validate) and reuse the S41 hold path
            # unconditionally, independent of risk_tiered.
            if shim.requires_human_review:
                self._hold_for_approval(loop_result, shim, drift_result, recovery_id)
                logger.info("Recovery escalated: %s", shim.escalation_reason)
                break

            # ── Step 3: Validate in sandbox ─────────────────────────
            loop_result.status = RecoveryStatus.VALIDATING
            validation = await self._validate_shim(shim, original_batch, drift_result)

            shim.validation_passed = validation["passed"]
            shim.post_kl_divergence = validation.get("post_kl")
            loop_result.shim = shim

            if validation["passed"]:
                if self._evaluator is not None:
                    # S18.1b path: collect the validated shim as a
                    # candidate and continue iterating to gather more.
                    validated_candidates.append((shim, validation))
                    logger.info(
                        "Candidate %d collected (post_kl=%s), continuing",
                        len(validated_candidates),
                        validation.get("post_kl"),
                    )
                    drift_result = self._update_drift_with_feedback(
                        drift_result, validation,
                    )
                    continue

                # ── Deploy or hold for approval (S41 risk gate) ─────
                if self._should_deploy(shim, drift_result):
                    self._deploy_shim(loop_result, shim, drift_result, recovery_id, validation)
                elif self._must_hold(shim):
                    self._hold_for_approval(loop_result, shim, drift_result, recovery_id)
                else:
                    loop_result.status = RecoveryStatus.VALIDATING
                    logger.info("Shim validated but auto_deploy=False, awaiting manual deploy")

                break
            else:
                logger.warning(
                    "Shim validation failed (iteration %d): %s",
                    iteration + 1,
                    validation.get("reason", "unknown"),
                )
                drift_result = self._update_drift_with_feedback(drift_result, validation)

        else:
            # Exhausted iterations
            if not validated_candidates:
                loop_result.status = RecoveryStatus.FAILED
                logger.error("Recovery loop exhausted %d iterations", self._config.max_iterations)

        # S18.1b: if we collected candidates, run the evaluator now
        if validated_candidates and self._evaluator is not None:
            winner_shim, winner_val = await self._select_winner_via_evaluator(
                validated_candidates, drift_result, original_batch, loop_result,
            )
            if winner_shim is not None:
                if self._should_deploy(winner_shim, drift_result):
                    self._deploy_shim(
                        loop_result, winner_shim, drift_result,
                        recovery_id, winner_val,
                    )
                elif self._must_hold(winner_shim):
                    self._hold_for_approval(
                        loop_result, winner_shim, drift_result, recovery_id,
                    )

        loop_result.total_latency_seconds = time.perf_counter() - start_time
        return loop_result

    # ────────────────────────────────────────────────────────────────
    # Cross-source auto-heal (candidate #5, opt-in)
    # ────────────────────────────────────────────────────────────────

    async def run_with_candidate_shim(
        self,
        drift_result: DriftDetectionResult,
        original_batch: BatchPayload,
        candidate_shim_code: str,
        sibling_source_id: str,
        recovery_id: Optional[str] = None,
    ) -> RecoveryLoopResult:
        """Try a sibling source's already-DEPLOYED shim against this
        source's own drifted batch, skipping diagnose+generate (no LLM
        call). The candidate is a borrowed *hypothesis*, not a verified
        fix for this source -- it still goes through the exact same
        ``_validate_shim`` sandbox check any generated shim does. A
        candidate that doesn't fit this batch fails validation and this
        returns FAILED; nothing here bypasses validation to force a deploy.

        ``generation_method="cross_source_borrowed"`` (not "template") means
        the existing S41 risk gate already does the right thing with no new
        logic: ``_should_deploy`` rejects any non-template shim under
        risk_tiered=True, so a borrowed fix holds for human approval under
        supervised deployments exactly like an LLM-generated one would.
        """
        start_time = time.perf_counter()
        # BUG-352: the caller passes the id of the recovery row it will update, so the
        # id this returns (and deploys under) is one that exists in the database.
        recovery_id = recovery_id or uuid.uuid4().hex[:16]
        loop_result = RecoveryLoopResult(
            drift_event_id=drift_result.batch_id,
            recovery_id=recovery_id,
            status=RecoveryStatus.VALIDATING,
        )
        logger.info(
            "Cross-source heal attempt: source=%s borrowing shim from=%s, drift_event=%s",
            drift_result.source_id, sibling_source_id, drift_result.batch_id,
        )

        shim = ShimResult(
            recovery_id=recovery_id,
            shim_code=candidate_shim_code,
            generation_method="cross_source_borrowed",
        )
        validation = await self._validate_shim(shim, original_batch, drift_result)
        shim.validation_passed = validation["passed"]
        shim.post_kl_divergence = validation.get("post_kl")
        loop_result.shim = shim

        if not validation["passed"]:
            loop_result.status = RecoveryStatus.FAILED
            logger.info(
                "Cross-source heal rejected: source=%s, reason=%s",
                drift_result.source_id, validation.get("reason", "unknown"),
            )
        elif self._should_deploy(shim, drift_result):
            self._deploy_shim(loop_result, shim, drift_result, recovery_id, validation)
        elif self._must_hold(shim):
            self._hold_for_approval(loop_result, shim, drift_result, recovery_id)
        else:
            loop_result.status = RecoveryStatus.VALIDATING
            logger.info("Cross-source shim validated but auto_deploy=False, awaiting manual deploy")

        loop_result.total_latency_seconds = time.perf_counter() - start_time
        return loop_result

    # ────────────────────────────────────────────────────────────────
    # ADR-002 proven repairs (phase 2a item 1)
    # ────────────────────────────────────────────────────────────────

    async def prove_repairs(
        self, drift_result: DriftDetectionResult, batch: BatchPayload,
        blocked: FrozenSet[Signature] = frozenset(),
        approved: Optional[Mapping[Signature, Dict[str, Any]]] = None,
        lapsed: FrozenSet[Signature] = frozenset(),
        declined: FrozenSet[Signature] = frozenset(),
    ) -> ProvenHealPlan:
        """Repair what the data proves, quarantine the rest, change nothing else.

        This, not ``run``, is the automatic path for a drifted batch. Each repair is
        proven on THIS batch against the baseline, every time: a standing shim would
        apply last week's proof to today's data, which is how a fix outlives the
        fault it fixed (a rescale left in place after upstream corrects its units
        divides good values). Order: renames, then retypes, then unit fixes, each
        found by re-running the detector on the rows the previous step produced;
        then the same checks once more on the final rows (ADR-002 safety net step 1,
        the sandbox). Anything still drifting quarantines the batch.

        ``blocked`` holds the repairs the post-heal canary rolled back for this source
        (ADR-002 safety net step 2, ``repair_canary``): one the batch would prove again
        is not applied, and the batch is quarantined with that reason. The plan's
        ``canary_evidence`` says, per stage, what the batch showed, so the canary can
        tell a repair that failed on its own column from drift elsewhere.

        ``approved`` maps the repairs a person approved for this source (``repair_proposals``) to who approved
        them and when. It authorizes, it does not apply: a unit change no batch can prove (BUG-622) is
        applied only when its signature is here, the approval was given for the baseline the batch is measured
        against (``approval["baseline"]``), and the batch still proves it. ``lapsed`` holds the repairs whose approval
        ended: they are proposed again, never applied. ``declined`` holds those a person rejected or revoked: none of
        them is applied, not even to a batch whose own digits prove it.
        """
        # detect() can block on Redis under the fleet state backend, and the rules
        # are a few passes over every row: keep both off the event loop.
        return await asyncio.to_thread(
            self._prove_repairs, drift_result, batch, blocked, approved or {}, lapsed, declined)

    @staticmethod
    def _findings(drift: DriftDetectionResult) -> Dict[str, Dict[str, Any]]:
        vectors = dict(getattr(drift, "drift_vectors", None) or {})
        if not vectors and getattr(drift, "drift_detected", False) and drift.drift_type is not None:
            vectors = {DriftType(drift.drift_type).value: dict(drift.drift_vector or {})}
        return vectors

    def _probe(
        self, batch: BatchPayload, rows: List[Dict[str, Any]], alive: List[int],
        columns: List[str], snapshot: Optional[Dict[str, Any]],
    ) -> Tuple[Dict[str, Dict[str, Any]], str]:
        """Run the drift checks on the kept rows, seen through the baseline's columns.

        A kept new column is projected out: the destination gains it (ADR-002 "New
        column"), and it must not read as schema drift against a baseline that never
        had it. record_state=False -- a proof must not feed the adaptive threshold.
        The batch's own id: the run's declared-key memory (``drift_detector._RunKeys``)
        holds this batch's keys under it, and a re-check of the batch must not find
        them as keys an earlier page delivered.
        """
        probe = BatchPayload(
            source_id=batch.source_id,
            batch_id=batch.batch_id,
            columns=columns,
            rows=[{c: rows[i][c] for c in columns if c in rows[i]} for i in alive],
            schema_snapshot=(
                {c: snapshot.get(c, "unknown") for c in columns} if snapshot is not None else None
            ),
            metadata=batch.metadata,
        )
        result = self._detector.detect(probe, record_state=False)
        return self._findings(result), getattr(result, "details", "")

    @staticmethod
    def _shifted_columns(
        rows: List[Dict[str, Any]], columns: List[str], baseline: Dict[str, Any],
    ) -> Dict[str, Tuple[float, float]]:
        """Each numeric column whose values ``location_shift`` finds moved from the
        baseline's, with (z, P(new > baseline)) (BUG-575)."""
        shifted: Dict[str, Tuple[float, float]] = {}
        for col in columns:
            values = [r.get(col) for r in rows if r.get(col) is not None]
            if values and (found := location_shift(values, baseline.get(col))) is not None:
                shifted[col] = found
        return shifted

    @staticmethod
    def _shift_reason(shifted: Dict[str, Tuple[float, float]]) -> str:
        moved = ", ".join(
            f"'{c}' (rank z={z:+.1f}, P(new > baseline)={p:.2f})" for c, (z, p) in sorted(shifted.items()))
        return (f"column(s) {moved} moved from the baseline's distribution, and no proven "
                "repair explains it")

    def unexplained_shift(
        self, drift: DriftDetectionResult, batch: BatchPayload,
    ) -> Optional[DriftDetectionResult]:
        """A statistical finding for a batch the detector passed whose numeric columns
        have moved (BUG-575), or None.

        /uasr/heal returns a batch with no drift as healed, so the detector's verdict
        alone decided it; but a x2.5 fault on a heavy-tailed column moves no count of
        its merged histogram bins and its mean by under 2 sigma (benchmark decoy_x2.5,
        seed 146: 156 rows of basket_value x2.5 returned healed=true). ADR-002 gives
        every returned row the sandbox's checks, so the clean batch gets the rank test
        the repaired rows get. The finding goes through ``prove_repairs`` like any
        other, which has no rule for it and quarantines the batch.
        """
        if drift.drift_detected or not batch.rows:
            return None
        source = batch.source_id
        baseline = self._detector.baseline_distributions(source)
        if not baseline:
            return None
        columns = list(self._detector.schema_baseline(source) or batch.columns)
        shifted = self._shifted_columns(batch.rows, columns, baseline)
        if not shifted:
            return None
        cols = sorted(shifted)
        vector = {
            "type": "statistical", "rule": "rank_location", "affected_columns": cols,
            "rank_z": {c: round(shifted[c][0], 3) for c in cols},
            "details": self._shift_reason(shifted),
        }
        return drift.model_copy(update={
            "drift_detected": True,
            "drift_type": DriftType.STATISTICAL,
            "severity": DriftSeverity.HIGH,
            "affected_columns": cols,
            "drift_vector": vector,
            "details": vector["details"],
            "drift_types": [DriftType.STATISTICAL],
            "drift_vectors": {DriftType.STATISTICAL.value: vector},
        })

    def _whole_batch_check(
        self, batch: BatchPayload, rows: List[Dict[str, Any]], held: Dict[int, str],
        repaired: set, columns: List[str], snapshot: Optional[Dict[str, Any]],
        baseline: Dict[str, Any], changed: bool = True,
    ) -> Tuple[set, Optional[str], Dict[int, str]]:
        """The sandbox's check of the batch's columns on EVERY row (BUG-575).

        The re-check above sees only the kept rows. When a repair holds rows aside, the
        kept rows are the ones its rule selected, not a sample of the batch: a /10**4
        fault on an int column fails the int cast on all but its missing values, and the
        few rows left carried a x2.5 fault on another column past every check, returned
        as healed. A held row's untouched cells are still the batch's evidence about
        their columns, so they are judged on all rows; a cell of a column a retype or
        rescale changed is left out of a held row, whose value there is not the repaired
        one. Then every numeric column takes the rank test (``location_shift``): a
        heavy-tailed column x2.5 behind a proven rename passed the detector's histogram
        re-check. Returns (failed columns, reason or None, rows to hold on their own).

        ``changed``: a repair that moves or alters values was applied (a rename, retype
        or rescale) or a row held. Only then does the full value hold
        (``_unrepaired_value_drift``) run: it exists to protect repaired output. A kept
        new column is no such repair -- it changes no value (ADR-002: the schema
        evolves) -- and PR #806's third review found a clean batch whose only change
        was a new column held whole for a value with a decimal place more than the
        baseline's sample showed: 38 of 40 batches of ten weight columns recorded to
        0.1 with 0.3% of readings at 0.05, against 0 of 40 on main. A batch flagged only
        by detection-only findings (duplicates, a null spike, volume) or whose only
        change is a new column comes back exactly as sent, so it gets what a clean batch
        gets -- the rank test,
        which ``unexplained_shift`` gives every clean batch -- and is never held for
        values a clean batch would return (ADR-002: detection-only faults alert and mark
        the run DEGRADED; they hold no rows). The real lane held 79 of 650 keyed-duplicate
        batches, every row, for clean values: 77 for one value with more decimal places
        than the baseline's sample showed (sk_wine, sk_breast_cancer, sk_diabetes,
        sm_star98), 2 for rows past a small baseline's range at the sandbox's 1e-3.
        Except one kind of value: one past the unit-fault reach, an order of magnitude
        past anything the baseline holds, is no clean value but the shape of a unit
        fault the detector could not prove, and returned beside the alert it is a wrong
        value under a flagged batch (the real lane's sm_randhie combo 35: hlthp x1000
        beside a null spike came back with 1000 for a true 1). That row is held, alone
        (``_rows_past_unit_reach``): PR #806 second review 4 found the whole batch held
        for it, and a clean heavy tail reaches that far now and then.
        """
        indices = range(len(rows))
        probe_rows = [
            {**rows[i], **{c: None for c in repaired if c in rows[i]}} if i in held else rows[i]
            for i in indices
        ]
        failed: set = set()
        details = ""
        if held:
            found, details = self._probe(batch, probe_rows, list(indices), columns, snapshot)
            for t in _BLOCKING:
                if t in found:
                    failed.update(_finding_columns(found[t]))
        shifted = self._shifted_columns(probe_rows, [c for c in columns if c not in failed], baseline)
        parts = []
        if failed:
            parts.append(f"the batch's rows, held ones included, fail the drift check: {details}")
        if shifted:
            parts.append(self._shift_reason(shifted))
        failed.update(shifted)
        rest = [c for c in columns if c not in failed and c not in repaired]
        unexplained: Dict[str, str] = {}
        row_holds: Dict[int, str] = {}
        if changed:
            unexplained = self._unrepaired_value_drift(probe_rows, rest, baseline)
        else:
            row_holds = self._rows_past_unit_reach(probe_rows, rest, baseline)
        if unexplained:
            parts.append("; ".join(f"column '{c}': {why}" for c, why in sorted(unexplained.items())))
        failed.update(unexplained)
        return failed, "; ".join(parts) or None, row_holds

    @staticmethod
    def _sandbox_columns(
        rows: List[Dict[str, Any]], columns: List[str], baseline: Dict[str, Any],
    ) -> Tuple[List[Tuple[str, Any, List[int], List[float]]], int]:
        """The numeric columns the sandbox's value hold tests -- ``(column, baseline
        distribution, row indices, values)`` -- and how many of them have histogram
        edges: the count its per-batch levels are split over (PR #806 review 5)."""
        tested = []
        for col in columns:
            dist = baseline.get(col)
            if dist is None or dist.role in _NO_DISTRIBUTION or dist.mean is None:
                continue
            idx = [i for i, r in enumerate(rows) if r.get(col) is not None]
            values = [rows[i][col] for i in idx]
            if not values or not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                                     and math.isfinite(v) for v in values):
                continue
            tested.append((col, dist, idx, values))
        k = sum(1 for _, dist, _, _ in tested if DriftDetector._baseline_edges(dist.histogram or {}) is not None)
        return tested, max(1, k)

    @staticmethod
    def _rows_past_unit_reach(
        rows: List[Dict[str, Any]], columns: List[str], baseline: Dict[str, Any],
    ) -> Dict[int, str]:
        """The rows of a batch the healer changed nothing in that hold a value past its
        column's unit-fault reach, with why (``_whole_batch_check``). Only those rows:
        the rest of the batch is what a clean batch would return."""
        tested, k = RecoveryLoop._sandbox_columns(rows, columns, baseline)
        out: Dict[int, str] = {}
        for col, dist, idx, values in tested:
            edges = DriftDetector._baseline_edges(dist.histogram or {})
            if edges is None:
                continue
            reach = RecoveryLoop._unit_fault_reach(
                edges, dist.decimals, len(values), int(sum(dist.histogram["counts"])), k)
            for i, v in zip(idx, values):
                if abs(v) > reach:
                    out.setdefault(i, (
                        f"column '{col}': {_short(v)} lies past {reach:g}, further past the "
                        "baseline's largest magnitude than its own values spread -- the size of a "
                        "unit error (x10^n) -- and no proven repair explains it"))
        return out

    @staticmethod
    def _unrepaired_value_drift(
        rows: List[Dict[str, Any]], columns: List[str], baseline: Dict[str, Any],
    ) -> Dict[str, str]:
        """Numeric columns of a batch the detector already flagged whose values changed
        though no proven rule repaired them (BUG-577, real-data lane), with why.

        The detector raises a numeric finding only when its KL also passes zeta, so a
        column it proves different (``_aligned_drift_p`` < 1e-6) can still read as
        "no drift": sm_fair affairs x10^-1 scored KL 0.14 at p = 5e-12, and rode out of
        a batch whose retype on another column was repaired, healed=true with every
        value a tenth of the truth. Once the batch is flagged, the sandbox is deciding
        what may be returned, not whether to alarm -- holding rows is the safe answer --
        so a proven difference of any size fails the column. So does a value with more
        decimal places than the column records (``ColumnDistribution.decimals``):
        sk_digits pixel_2_7 x10^-4 put its 13 non-zero values (whole numbers) at 1e-4..
        1.6e-3, all inside the baseline's first bin with its zeros, below any
        histogram's reach, and no value of the column was ever written so. Detection
        thresholds are untouched: a clean batch never reaches this check.

        PR #806 review 5: the past-range test's 1e-3 is for the whole batch, split
        over the numeric columns it tests (Bonferroni). Per column, clean 30-column
        batches whose only fault was a proven rename were held 2 times in 150. The
        unit-fault reach takes the same per-batch level (``_unit_fault_reach``).
        """
        failed: Dict[str, str] = {}
        tested, k = RecoveryLoop._sandbox_columns(rows, columns, baseline)
        level = _SANDBOX_P / k
        for col, dist, _, values in tested:
            if dist.decimals is not None:
                # Whole values have no places (the baseline's decimals skip them too);
                # repr(0.0) would otherwise count one.
                extra = sum(1 for v in values if v != math.floor(v)
                            and DriftDetector._decimal_places(v) > dist.decimals)
                if extra:
                    failed[col] = (
                        f"{extra} value(s) carry more decimal places than the column records "
                        f"({_precision(dist.decimals)}), and no proven repair explains them")
                    continue
            edges = DriftDetector._baseline_edges(dist.histogram or {})
            if edges is None:
                continue
            counts = DriftDetector._histogram_on_edges(values, edges)["counts"]
            # Rows past the baseline's range, by the exact past-range test at the
            # sandbox's level. Merge of heal-hardening: this was a Chebyshev bound
            # (``_outlier_p``) on the baseline's SAMPLE std, which understates a heavy
            # tail many times over; hardening deleted it, and no proof may stand on it.
            # The exact test holds for any distribution, so a clean batch is held by it
            # at most _SANDBOX_P of the time, over all its tested columns.
            below, above = int(counts[0]), int(counts[-1])
            n0 = int(sum(dist.histogram["counts"]))
            p_end = _end_rows_p(below, above, len(values), n0)
            if p_end < level:
                failed[col] = (
                    f"{below + above} value(s) lie past the baseline's range, more than chance "
                    f"explains (exact p = {p_end:.1e}), and no proven repair explains them")
                continue
            if why := RecoveryLoop._past_unit_reach(values, edges, dist.decimals, n0, k):
                failed[col] = why
                continue
            p = DriftDetector._aligned_drift_p(counts, dist.histogram["counts"])
            if p < _SIG_P:
                failed[col] = (
                    f"its values differ from the baseline's (p = {p:.1e}), and no proven "
                    "repair explains it")
        return failed

    @staticmethod
    def _contradicts(rows: List[Dict[str, Any]], baseline: Dict[str, Any], sig: Signature,
                     applied: FrozenSet[Signature] = frozenset(),
                     kept: Optional[Tuple[int, ...]] = None) -> bool:
        """Whether this batch proves a watched repair wrong (ADR-002 canary: "any
        regression rolls it back"), given ``rows`` as the proof left them.

        PR #806 review (R1): the repair's output is judged where the repair put it. A
        repair this batch applied (``applied``) already wrote its output into ``rows``
        under the baseline's column -- the renamed values under the old name, the
        cast-back values, the values divided by the factor -- so that output is read
        there, as it is, from the rows the proof kept (``kept``). Reading a rename's
        values under the name they arrived with found none once the rename had run, and
        a rescale's restored values were divided a second time: a rename by normalised
        name onto a different quantity (Amount <- amount = 0.6 x gross) was never
        rolled back and was kept, returning wrong rows on every small batch after the
        large one that showed it. A repair the batch did not apply is judged on the
        output it would have given: the values under its input name, cast or divided.

        Steady-state seeds 194 and 336 rolled back a correct str->float retype and a
        correct rename because a later clean batch failed to prove them again: the
        retype's cast-back values and the rename's fingerprint both pass a moment check
        against the baseline's SAMPLE std, which a lognormal column fails on clean
        batches (std 188-261 against a baseline's 342, inflated by one far value), and
        the rollback then blocked the mapping on every later batch. Failing a proof of
        sameness is no evidence of a difference. The evidence is the repair's own output
        on its column -- the renamed column's values, the cast-back values, the values
        divided by the factor -- shown to differ from the baseline by the detector's
        exact, distribution-free tests at its 1e-6 level (``_aligned_drift_p``,
        ``_rank_shift``, the label G test), or values that are mostly not of the
        column's kind at all. The x7-on-a-x100 regression the canary exists for fails
        those by orders of magnitude.

        An identifier or date carries no distribution (BUG-573): only the kind test
        applies. A repair the batch does not exercise (its input column is absent) is
        not contradicted.
        """
        kind, column, param = sig
        done = sig in applied
        if done:
            source_rows = rows if kept is None else [rows[i] for i in kept if i < len(rows)]
            values = [v for r in source_rows if (v := r.get(column)) is not None]
        else:
            source = param if kind == "rename" else column
            values = [v for r in rows if (v := r.get(source)) is not None]
        if len(values) < 2:
            return False
        dist = baseline.get(column)
        if dist is None:
            return False
        numeric = DriftDetector._baseline_edges(dist.histogram or {}) is not None and dist.mean is not None
        if kind == "retype" and not done:
            target = canonical_type(param.rsplit("->", 1)[-1])
            cast = [cast_losslessly(v, target, dist.written_as) for v in values] if target else []
            values = [out for ok, out in cast if ok and out is not None]
            if len(values) * 2 < len(cast):
                return True  # most values no longer cast back: the type change is another one
        if numeric:
            nums = []
            for v in values:
                ok, out = cast_losslessly(v, "float")
                if ok and out is not None and math.isfinite(out):
                    nums.append(out)
            if len(nums) * 2 < len(values):
                return True  # the column now holds mostly non-numbers
            if kind == "rescale" and not done:
                nums = [v / float(param) for v in nums]
        if dist.role in _NO_DISTRIBUTION or len(values) < 2:
            return False
        if numeric:
            if len(nums) < 2:
                return False
            counts = DriftDetector._histogram_on_edges(nums, DriftDetector._baseline_edges(dist.histogram))
            return (DriftDetector._aligned_drift_p(counts["counts"], dist.histogram["counts"]) < _SIG_P
                    or DriftDetector._rank_shift(nums, dist) is not None)
        cats = (dist.histogram or {}).get("categories")
        if isinstance(cats, dict) and cats:
            return DriftDetector._categorical_significant(Counter(str(v) for v in values), cats)
        return False

    @staticmethod
    def _past_unit_reach(
        values: List[float], edges: List[float], decimals: Optional[int], n0: int = 0, columns: int = 1,
    ) -> Optional[str]:
        reach = RecoveryLoop._unit_fault_reach(edges, decimals, len(values), n0, columns)
        far = [v for v in values if abs(v) > reach]
        if not far:
            return None
        return (f"{len(far)} value(s) (e.g. {_short(far[0])}) lie past {reach:g}, further past "
                "the baseline's largest magnitude than its own values spread -- the size of a "
                "unit error (x10^n) -- and no proven repair explains them")

    @staticmethod
    def _unit_fault_reach(
        edges: List[float], decimals: Optional[int] = None, m: int = 0, n0: int = 0, columns: int = 1,
    ) -> float:
        """The largest magnitude an unrepaired value of a flagged batch may have before
        the sandbox holds it as an unproven unit fault (merge of heal-hardening).

        No test proves one row past the range: sk_digits rename + x10^4 left
        pixel_3_7's one non-zero value at 10000.0 against a baseline of 1075 zeros and
        three 1s (exact past-range p ~ 0.4), and it came back healed. Hardening removed
        the Chebyshev bound that held it: it reads the baseline's SAMPLE std, which a
        heavy tail understates many times over. This reads the baseline's min and max
        only. A value is held past the baseline's largest magnitude times the larger of
        _UNIT_STEP (the smallest x10^n the rescale stage repairs) and the baseline's own
        dynamic range -- largest over smallest magnitude, or, when it holds zero, over
        the larger of its histogram's resolution and the column's recorded precision (a
        column of whole numbers has no non-zero magnitude below 1; an all-zero baseline
        then reaches _UNIT_STEP units, so sk_digits' rare clean 1.0 in a pixel whose
        baseline drew only zeros is returned). A heavy tail spans many decades, so its reach
        grows with it; a compact column's is 10x to 50x. A fixed 10x held 2-11% of clean
        heavy-tailed batches.
        A hold costs recall, never a false alarm: only a flagged batch reaches it.
        A value merely past the range is not held: a clean lognormal batch's 189.98
        against a 91.97 max quarantined a proven rename (test_heal_phase2b_batch).

        PR #806 second review 4: a level per batch, split over the ``columns`` tested,
        as the past-range test's (review 5). Clean holds come from heavy tails, and a
        power-law tail lets the baseline bound them by itself: ``n0`` values of a tail
        of index a span a dynamic range D ~ n0^(1/a), so a clean value of an ``m``-row
        batch passes top * D^c with chance ~ (m / n0) * n0^-c, whatever a is. c is the
        smallest power >= 1 that puts that at _SANDBOX_P / columns. With no batch
        given (m = 0) the reach is the plain top * max(_UNIT_STEP, D). Clean one-column
        batches of 5-300 rows (1,000 seeds per baseline size): lognormal(0, 2) and
        (0, 2.5) never held; pareto(1.2) 0.1% at 200 baseline rows, 0.3% at 100, 0.5%
        at 50 (0.4%, 2.5% and 9.5% at the plain reach). Ten heavy-tailed columns (the
        review's shapes, 300-row batches, 200-row baselines): clean batches with a row
        past the reach fell from 14-18% to 0-1% (pareto, zipf) and from 7.7% to 0
        (lognormal). A compact column keeps its _UNIT_STEP floor: a 0/1 count x100 is
        still held, as is sm_randhie combo 35's x1000.
        """
        lo, hi = edges[0], edges[-1]
        top = max(abs(lo), abs(hi))
        unit = 10.0 ** -decimals if decimals is not None else 0.0
        if top == 0:
            return _UNIT_STEP * unit
        if lo > 0:
            smallest = lo
        elif hi < 0:
            smallest = -hi
        else:
            smallest = max((hi - lo) / max(len(edges) - 1, 1), unit)
        power = 1.0
        if m > 0 and n0 > 1:
            power = max(1.0, math.log(m * columns / (n0 * _SANDBOX_P)) / math.log(n0))
        span = top / smallest
        # A column spanning hundreds of decades has no unit-sized step past it.
        factor = span ** power if power * math.log(span) < 700 else math.inf
        return top * max(_UNIT_STEP, factor)

    def _prove_repairs(
        self, drift: DriftDetectionResult, batch: BatchPayload,
        blocked: FrozenSet[Signature] = frozenset(),
        approved: Optional[Mapping[Signature, Dict[str, Any]]] = None,
        lapsed: FrozenSet[Signature] = frozenset(),
        declined: FrozenSet[Signature] = frozenset(),
    ) -> ProvenHealPlan:
        approved = approved or {}
        shifted: Dict[str, Dict[str, Any]] = {}  # the columns only an approval let through, with their proofs
        source = batch.source_id
        schema = self._detector.schema_baseline(source) or {}
        baseline = self._detector.baseline_distributions(source)
        # Shallow copies: a repair replaces a value, never mutates one, so batch.rows
        # stays exactly as it arrived and is what a quarantined row reports.
        rows = [dict(r) for r in batch.rows]
        alive = list(range(len(rows)))
        held: Dict[int, str] = {}
        repairs: List[ProvenRepair] = []
        proposals: List[ProvenRepair] = []
        unproven: List[str] = []
        snapshot = dict(batch.schema_snapshot) if batch.schema_snapshot else None
        findings = self._findings(drift)
        alerts = {t: v for t, v in findings.items() if t in _DETECTION_ONLY}
        # What the canary reads (repair_canary.judge). A stage the batch never reached,
        # because an earlier fault was not proven, stays None: it showed nothing.
        failed_columns: set = set()
        retype_seen: Optional[Dict[str, Any]] = None
        scale_seen: Optional[List[str]] = None
        # Columns whose every valued row is held because their change is unproven: the
        # whole-batch check judges them on no row (their held cells are the fault).
        voided: set = set()

        def keep_alive() -> List[int]:
            return [i for i in alive if i not in held]

        refused: set = set()

        def refuse_blocked(sig: Signature) -> bool:
            if sig not in blocked:
                return False
            # Not a failed column: the batch is quarantined through `unproven`, and
            # counting it as a failure rolled back every other watch on the column
            # (review of 342dd7f: a blocked x100 rolled back a correct x1000).
            refused.add(sig)
            unproven.append(
                f"the {sig[0]} repair on column '{sig[1]}' was rolled back by the post-heal "
                "canary for this source, so it is not applied again (ADR-002 safety net step 2)")
            return True

        # 1. Renames and new columns.
        change = findings.get(DriftType.SCHEMA.value) or {}
        if change.get("type") == "schema_change":
            added = sorted(change.get("added") or [])
            removed = sorted(change.get("removed") or [])
            renames, reasons = prove_renames(added, removed, rows, baseline)
            unproven.extend(reasons)
            failed_columns.update(set(removed) - {old for old, _ in renames.values()})
            for new, (old, proof) in renames.items():
                if refuse_blocked(repair_signature("rename", old, proof)):
                    continue
                rows = [{(old if k == new else k): v for k, v in r.items()} for r in rows]
                if snapshot is not None and new in snapshot:
                    snapshot[old] = snapshot.pop(new)
                repairs.append(ProvenRepair(type="rename", column=old, proof=proof))
            for col in added:
                if col not in renames:
                    repairs.append(ProvenRepair(type="new_column", column=col, proof={
                        "rule": "schema_evolves", "kept": True,
                        "rows_with_value": sum(1 for r in rows if r.get(col) is not None),
                    }))

        columns = list(schema) if schema else list(batch.columns)
        final: Optional[Dict[str, Dict[str, Any]]] = None
        final_details = ""
        if not unproven:
            # 2. Retypes: every value casts back exactly, or its row is quarantined.
            first, first_details = self._probe(batch, rows, alive, columns, snapshot)
            vec = first.get(DriftType.SCHEMA.value) or {}
            retype_seen = dict(vec.get("new_types") or {}) if vec.get("type") == "type_change" else {}
            if vec.get("type") == "type_change":
                for col, old_t in sorted((vec.get("old_types") or {}).items()):
                    new_t = (vec.get("new_types") or {}).get(col)
                    target = canonical_type(old_t)
                    if refuse_blocked(repair_signature("retype", col, {"from": new_t, "to": old_t})):
                        continue
                    if target is None:
                        failed_columns.add(col)
                        unproven.append(
                            f"column '{col}' changed type from {old_t!r} to {new_t!r} and no "
                            f"lossless cast back to {old_t!r} is defined")
                        continue
                    dist = baseline.get(col)
                    written_as = dist.written_as if dist is not None else None
                    cast = failed = 0
                    casts: Dict[int, Any] = {}
                    uncastable: Dict[int, Any] = {}
                    for i in alive:
                        if col not in rows[i]:
                            continue
                        value = rows[i][col]
                        ok, out = cast_losslessly(value, target, written_as)
                        if ok:
                            casts[i] = out
                        else:
                            uncastable[i] = value
                    # BUG-577 (real-data lane, ADR-002 accuracy rule): the cast must also
                    # give back the column's own values. COMPAS priors_count x2.5 cast its
                    # whole-valued floats back to int and returned 5 for a true 2. If the
                    # cast values fail the distribution proof the change is more than a
                    # type, and no row of the column can be trusted -- the whole-valued
                    # ones least of all: every row carrying the column is held. A null
                    # there is held too: returning only the null rows made the re-check
                    # read the column as 100% null (a null-rate alert the batch never had).
                    proven, why_not = prove_cast_values(
                        [v for v in casts.values() if v is not None], dist)
                    # PR #806 review 3: a value with a fraction where the column records
                    # whole numbers is no failed cast of its own row: the column's values
                    # changed (x2.5 sends an odd count as 7.5), and the whole-valued
                    # ones cast back to the wrong ints. prove_cast_values saw only those,
                    # and the 7.5 held only its own row. Non-numeric junk ("n/a") is a
                    # value that does not cast; it still holds only its own row.
                    # BUG-722: the same for numbers in a text column, against the decimal places its texts have.
                    if proven and (target == "int" or (target == "str" and written_as)):
                        arrived = [v for i in alive if (v := rows[i].get(col)) is not None
                                   and (target == "int" or not isinstance(v, str))]
                        places = used = 0
                        if target == "str":
                            places, used = decimal_places(written_as), dist.decimals
                            places, used = (used if places is None else places), (places if used is None else used)
                        why_not = _changed_on_the_way(arrived, places, used) or ""
                        proven = not why_not
                    if not proven:
                        failed_columns.add(col)
                        voided.add(col)
                        for i in alive:
                            if col in rows[i]:
                                held.setdefault(i, (
                                    f"column '{col}' arrived as {new_t!r}; a lossless cast back to "
                                    f"{old_t!r} is not proof here: {why_not}"))
                        alive = keep_alive()
                        if snapshot is not None:
                            snapshot[col] = old_t
                        continue
                    for i, value in uncastable.items():
                        failed += 1
                        why = why_not_cast(value, target, written_as)
                        held.setdefault(i, (
                            f"column '{col}': value {_short(value)} does not cast losslessly "
                            f"back to {old_t}{': ' if why else ''}{why}"))
                    for i, out in casts.items():
                        value = rows[i][col]
                        if type(out) is not type(value) or out != value:
                            cast += 1
                            rows[i] = {**rows[i], col: out}
                    alive = keep_alive()
                    if snapshot is not None:
                        snapshot[col] = old_t
                    if failed and all(out is None for out in casts.values()):
                        continue  # every value is held: nothing was repaired
                    repairs.append(ProvenRepair(type="retype", column=col, proof={
                        "rule": "lossless_round_trip", "from": new_t, "to": old_t,
                        "values_cast": cast, "rows_quarantined": failed,
                    }))
                second, second_details = self._probe(batch, rows, alive, columns, snapshot)
            elif vec:
                failed_columns.update(_finding_columns(vec))
                unproven.append(first_details if vec.get("type") == "lost_digits"
                                else f"schema still differs from the baseline: {first_details}")
                second, second_details = first, first_details
            else:
                second, second_details = first, first_details

            if not unproven:
                if DriftType.SCHEMA.value in second:
                    failed_columns.update(_finding_columns(second[DriftType.SCHEMA.value]))
                    unproven.append(f"schema still differs after the proven repairs: {second_details}")
                if DriftType.SEMANTIC.value in second:
                    failed_columns.update(_finding_columns(second[DriftType.SEMANTIC.value]))
                    unproven.append(
                        "semantic drift has no proven repair; fixes that are not proven are never "
                        "applied automatically (ADR-002)")
                # 3. Unit or scale faults, one column at a time.
                stat = second.get(DriftType.STATISTICAL.value) or {}
                scale_seen = sorted(stat.get("affected_columns") or [])
                for col in scale_seen:
                    dist = baseline.get(col)
                    values = [rows[i][col] for i in alive if rows[i].get(col) is not None]
                    in_force, ended = _decided_factors(approved, lapsed, col, dist.identity() if dist else None)
                    power, proof = prove_scale(values, dist, in_force, ended)
                    if power is not None and refuse_blocked(repair_signature("rescale", col, proof)):
                        continue
                    if power is None or dist is None:
                        failed_columns.add(col)
                        unproven.append(
                            f"column '{col}' drifted statistically and no proven repair applies: "
                            f"{proof['reason']}")
                        continue
                    restored = {i: restore_scaled(rows[i][col], power, dist.value_kind, dist.decimals)
                                for i in alive if rows[i].get(col) is not None}
                    # A real x10**n fault is exactly invertible for every value; one that
                    # is not is evidence the factor is wrong (a x7 fault "fitting" x10),
                    # so it voids the proof for the whole column, not just that row.
                    inexact = [i for i, v in restored.items() if v is None]
                    if inexact:
                        failed_columns.add(col)
                        unproven.append(
                            f"column '{col}': {len(inexact)} value(s) are not exactly "
                            f"{10.0 ** power:g} times any {dist.value_kind or 'number'} recorded "
                            f"to the column's precision ({_precision(dist.decimals)}), so the "
                            "unit factor is not proven")
                        continue
                    if digits_lost(restored.values(), dist):
                        failed_columns.add(col)
                        unproven.append(
                            f"column '{col}': its values carry more digits than these do, so digits were lost on the "
                            f"way and dividing by {10.0 ** power:g} does not bring them back")
                        continue
                    sig = repair_signature("rescale", col, proof)
                    if proof.get("approved"):
                        # A person approved this factor for this column (ADR-002 phase 2c) and the batch still
                        # proves it: the repair is applied like any other, and its proof says who approved it.
                        proof = {**proof, "approval": approved[sig]}
                        if proof["mean_z"] > _RATE_MEAN_Z:
                            shifted[col] = proof
                    elif sig in declined or proof.get("rate_not_excluded"):
                        # The repair is proposed with its proof and not applied: the batch is held as sent. BUG-622:
                        # every value restores exactly, but a conversion by a rate near the factor gives values that do
                        # too (integer cents of a two-decimal amount: any whole number does), and the batch's
                        # distribution cannot tell a rate near 1 from none. And what a person rejected or revoked is not
                        # applied to any batch, not even to one whose digits rule a rate out.
                        why = ("a person rejected or revoked that repair for this source, so it is proposed (see "
                               "proposed_repairs) and not applied until somebody approves it" if sig in declined else
                               "these values do not rule out a conversion by a rate near that, so that repair is "
                               "proposed (see proposed_repairs) and not applied")
                        # Not a failed column (as in ``refuse_blocked``): a batch in cents says nothing about the x10 or
                        # the cast that brought the column back before, and counting it as a failure rolled those back.
                        refused.add(sig)
                        proposals.append(ProvenRepair(type="rescale", column=col, proof=proof))
                        unproven.append(f"column '{col}': every value restores exactly by {10.0 ** power:g}, but {why}")
                        continue
                    outside = 0
                    for i, value in restored.items():
                        sent = rows[i][col]
                        if not in_baseline_range(value, dist):
                            why = "is still outside the baseline range"
                        elif reads_better_as_sent(sent, value, dist):
                            # On the day a feed changes over, rows still in the old unit can be among the new ones. $42
                            # divides to $0.42 as exactly as 4200 does to $42, and a row with two readings is not a
                            # row the batch proves.
                            why = (f"is {_short(value)}, which is outside everything the baseline holds, while as sent it is "
                                   "an ordinary value of the column: the row may still be in the old unit")
                        else:
                            rows[i] = {**rows[i], col: value}
                            continue
                        outside += 1
                        held.setdefault(i, f"column '{col}': {_short(sent)} scaled back by {10.0 ** power:g} {why}")
                    alive = keep_alive()
                    repairs.append(ProvenRepair(
                        type="rescale", column=col, proof={**proof, "rows_quarantined": outside}))
                final, final_details = (
                    self._probe(batch, rows, alive, columns, snapshot) if stat else (second, second_details))

        # 4. The sandbox: the repaired rows must pass the same checks.
        if final is not None and not unproven:
            still = [t for t in _BLOCKING if t in final]
            for t in still:
                failed_columns.update(_finding_columns(final[t]))
            if still:
                unproven.append(
                    f"the repaired rows still fail the drift check ({', '.join(still)}): {final_details}")
            else:
                cols, reason, row_holds = self._whole_batch_check(
                    batch, rows, held,
                    {r.column for r in repairs if r.type in ("retype", "rescale")} | voided,
                    columns, snapshot, baseline,
                    changed=bool(held or any(r.type != "new_column" for r in repairs)))
                failed_columns.update(cols)
                if reason:
                    unproven.append(reason)
                for i, why in row_holds.items():
                    held.setdefault(i, why)
                alive = keep_alive()
        if final is not None:
            alerts.update({t: v for t, v in final.items() if t in _DETECTION_ONLY})

        proven = {s for s in (repair_signature(r.type, r.column, r.proof) for r in repairs) if s}
        evidence = {
            # Recorded before a fault elsewhere voids the batch: a repair that proved
            # again is still evidence it holds, whatever else the batch got wrong.
            "proven": proven,
            "failed_columns": failed_columns,
            "refused": refused,
            "retype_seen": retype_seen,
            "scale_seen": scale_seen,
            "columns": set(batch.columns).union(*(r.keys() for r in batch.rows)),
            # Whether the batch is evidence AGAINST a watched repair, not merely a
            # failure to prove it again (seeds 194/336; ``repair_canary.judge``).
            "contradicts": functools.partial(
                self._contradicts, rows, baseline, applied=frozenset(proven), kept=tuple(alive)),
        }
        if unproven:
            reason = "; ".join(unproven)
            for i in alive:
                held[i] = reason
            # A repair that would have run under an approval is reported all the same, or whoever counts what waits for a
            # person never hears that this one no longer does.
            proposals += [r for r in repairs if r.proof.get("approval")]
            alive, repairs = [], []
        elif shifted:
            alerts[MEAN_SHIFT_ALERT] = _mean_shift(shifted)
        return ProvenHealPlan(
            canary_evidence=evidence,
            rows=[rows[i] for i in alive],
            quarantined_rows=[
                QuarantinedRow(index=i, row=batch.rows[i], reason=held[i]) for i in sorted(held)
            ],
            repairs=repairs,
            proposals=proposals,
            alerts=[_alert(t, v) for t, v in alerts.items()],
            unproven=unproven,
        )

    # ────────────────────────────────────────────────────────────────
    # Internal steps
    # ────────────────────────────────────────────────────────────────

    async def _diagnose(self, drift: DriftDetectionResult, iteration: int):
        """Run the Reflector agent."""
        ctx = AgentContext(
            user_prompt="Diagnose data drift",
            task_description=f"Analyze drift event (iteration {iteration + 1})",
            metadata={
                "drift_result": drift.model_dump(),
                "iteration": iteration,
            },
        )

        result = await self._reflector.execute(ctx)
        if result.succeeded and "diagnosis" in result.artifacts:
            return result.artifacts["diagnosis"]

        logger.warning("Reflector failed: %s", result.error)
        return None

    async def _generate_shim(self, drift, diagnosis, recovery_id: str):
        """Run the Actuator agent."""
        ctx = AgentContext(
            user_prompt="Generate recovery shim",
            task_description="Create a JIT transformation to bridge data drift",
            metadata={
                "diagnosis": diagnosis.model_dump() if hasattr(diagnosis, "model_dump") else diagnosis,
                "drift_result": drift.model_dump(),
                "drift_type": drift.drift_type.value if drift.drift_type else "unknown",
                "drift_vector": drift.drift_vector,
                "recovery_id": recovery_id,
            },
        )

        result = await self._actuator.execute(ctx)
        if result.succeeded and "shim" in result.artifacts:
            return result.artifacts["shim"]

        logger.warning("Actuator failed: %s", result.error)
        return None

    async def _validate_shim(
        self,
        shim: ShimResult,
        original_batch: BatchPayload,
        drift: DriftDetectionResult,
    ) -> Dict[str, Any]:
        """
        Validate the shim by:
          1. Executing the transform function in a sandboxed environment
          2. Computing post-shim distributions
          3. Checking if D_KL is reduced to nominal levels
        """
        if not shim.shim_code or not original_batch.rows:
            return {"passed": False, "reason": "Empty shim or batch"}

        try:
            # Execute shim in restricted namespace. BUG-259/260: off the event loop
            # (exec of generated code plus a deep copy of the batch), and bounded by
            # sandbox_timeout_seconds, which was configured but never applied. A
            # thread cannot be killed, so a runaway shim still occupies one worker
            # thread -- but the service keeps answering and the shim is rejected.
            try:
                transformed_rows = await self._run_shim_bounded(shim.shim_code, original_batch.rows)
            except asyncio.TimeoutError:
                logger.error("Shim validation timed out after %ss", self._config.sandbox_timeout_seconds)
                return {
                    "passed": False,
                    "reason": f"Shim did not finish within {self._config.sandbox_timeout_seconds:g}s",
                }

            if not transformed_rows:
                return {"passed": False, "reason": "Shim produced empty output"}

            # Build a new batch from transformed data
            transformed_batch = BatchPayload(
                source_id=original_batch.source_id,
                batch_id=f"{original_batch.batch_id}_shimmed",
                columns=original_batch.columns,
                rows=original_batch.rows,
                schema_snapshot=original_batch.schema_snapshot,
            )
            set_transformed_rows(transformed_batch, transformed_rows)

            # Re-run drift detection on transformed data. record_state=False:
            # this is a probe on a candidate shim, not a live observation —
            # it must not feed kl_history / the adaptive zeta the Monitor
            # loop uses, or a failed validation poisons every later event.
            # detect() can do a blocking Redis round-trip under the redis state backend.
            post_drift = await asyncio.to_thread(
                self._detector.detect, transformed_batch, record_state=False)

            if not post_drift.drift_detected:
                return {
                    "passed": True,
                    "post_kl": 0.0,
                    "reason": "Drift fully resolved",
                }

            # Check if KL divergence reduced sufficiently
            post_kl = post_drift.kl_divergence or 0.0
            pre_kl = drift.kl_divergence or 0.0

            if pre_kl > 0 and post_kl < pre_kl * self._config.kl_reduction_target:
                return {
                    "passed": True,
                    "post_kl": post_kl,
                    "reason": f"KL reduced from {pre_kl:.4f} to {post_kl:.4f}",
                }

            # For schema drift: pass once the SCHEMA problem specifically is
            # resolved, even if the corrected batch also shows unrelated
            # statistical/semantic drift -- a real-world schema migration
            # commonly co-occurs with ordinary data variation, and that is a
            # separate problem the Monitor loop will independently diagnose
            # on a later batch, not evidence this shim failed.
            #
            # Before this fix the condition was `not post_drift.drift_detected`
            # -- provably dead code, since it can never be True here: falling
            # into this branch already required `post_drift.drift_detected`
            # to be True (line 339 returns first otherwise), so this could
            # never diverge from that check. The result: a correct schema
            # shim was silently rejected whenever the corrected batch also
            # carried incidental statistical noise. Root-caused live against
            # a staged deployment, 2026-08-31 (docs/superpowers/specs/
            # 2026-08-31-uasr-live-validation-and-benchmark.md).
            if drift.drift_type == DriftType.SCHEMA and post_drift.drift_type != DriftType.SCHEMA:
                return {
                    "passed": True,
                    "post_kl": post_kl,
                    "reason": (
                        "Schema drift resolved"
                        + (
                            f" (residual {post_drift.drift_type.value} drift is a separate signal)"
                            if post_drift.drift_detected else ""
                        )
                    ),
                }

            if post_drift.drift_type == DriftType.SCHEMA:
                return {
                    "passed": False,
                    "post_kl": post_kl,
                    "reason": f"Schema drift still present after the shim: {post_drift.details}",
                }

            return {
                "passed": False,
                "post_kl": post_kl,
                "reason": (
                    f"Insufficient improvement: pre_kl={pre_kl:.4f}, post_kl={post_kl:.4f}, "
                    f"target=<{pre_kl * self._config.kl_reduction_target:.4f}"
                ),
            }

        except Exception as exc:
            logger.error("Shim validation error: %s", exc)
            return {"passed": False, "reason": f"Execution error: {exc}"}

    @staticmethod
    def _sandbox_execute(shim_code: str, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Execute a shim's transform() function in a restricted namespace.
        The source is statically checked first (see _validate_shim_source).
        """
        _validate_shim_source(shim_code)
        shim_logging = _shim_logging()

        def _import(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "logging":
                return shim_logging
            raise ImportError(f"import of '{name}' is not allowed in a shim")

        allowed_globals = {
            "__builtins__": {
                "len": len, "min": min, "max": max, "abs": abs, "sum": sum,
                "int": int, "float": float, "str": str, "bool": bool,
                "list": list, "dict": dict, "set": set, "tuple": tuple,
                "range": range, "enumerate": enumerate, "zip": zip,
                "isinstance": isinstance, "type": type, "round": round,
                "None": None, "True": True, "False": False,
                "ValueError": ValueError, "TypeError": TypeError,
                "KeyError": KeyError, "Exception": Exception,
                "__import__": _import,
            },
            # Never the real module: logging.os / logging.sys were a way out (BUG-258).
            "logging": shim_logging,
        }

        # Single namespace: module-level shim constants (e.g. _CLIP_MAX) must
        # live in the same dict that is transform().__globals__, otherwise names
        # referenced from inside transform() do not resolve. Separate
        # globals/locals dicts break that (classic two-dict exec gotcha).
        exec(shim_code, allowed_globals)  # noqa: S102

        transform_fn = allowed_globals.get("transform")
        if not callable(transform_fn):
            raise ValueError("Shim does not define a callable `transform` function")

        # Deep copy rows to prevent mutation
        import copy
        safe_rows = copy.deepcopy(rows)

        result = transform_fn(safe_rows)

        if not isinstance(result, list):
            raise ValueError(f"transform() returned {type(result).__name__}, expected list")

        return result

    @staticmethod
    def _update_drift_with_feedback(
        drift: DriftDetectionResult,
        validation: Dict[str, Any],
    ) -> DriftDetectionResult:
        """Enrich the drift result with validation feedback for the next iteration."""
        drift.details += f" | Validation feedback: {validation.get('reason', 'N/A')}"
        if "post_kl" in validation:
            drift.drift_vector["prev_post_kl"] = validation["post_kl"]
        return drift

    # ────────────────────────────────────────────────────────────────
    # S41: risk-tiered deploy decision + human-in-the-loop hold
    # ────────────────────────────────────────────────────────────────

    def _should_deploy(
        self,
        shim: ShimResult,
        drift_result: DriftDetectionResult,
    ) -> bool:
        """Whether a validated shim may deploy without a human.

        risk_tiered=False (default) preserves pre-S41 behavior: deploy
        whenever auto_deploy is on. risk_tiered=True applies the policy —
        under AUTO mode only deterministic ``template`` shims at low/medium
        severity self-deploy; SUPERVISED/MONITOR_ONLY always hold, and
        LLM/fallback shims or high/critical severity always hold.

        ADR-002: whatever risk_tiered says, only a ``template`` shim may deploy
        without a human. An LLM-written, fallback or borrowed shim is a proposal: it
        is never applied automatically, only held for review.
        """
        if not self._config.auto_deploy:
            return False
        if (shim.generation_method or "template") != "template":
            return False
        if not self._config.risk_tiered:
            return True
        if self._config.mode != RecoveryMode.AUTO:
            return False
        severity = (drift_result.severity or "medium").lower()
        return severity in ("low", "medium")

    def _must_hold(self, shim: ShimResult) -> bool:
        """A validated shim that may not deploy goes to the approval queue, not limbo."""
        return self._config.risk_tiered or (shim.generation_method or "template") != "template"

    def _hold_for_approval(
        self,
        loop_result: RecoveryLoopResult,
        shim: ShimResult,
        drift_result: DriftDetectionResult,
        recovery_id: str,
    ) -> None:
        """Park a validated shim in PENDING_APPROVAL — fail-closed, no deploy."""
        loop_result.status = RecoveryStatus.PENDING_APPROVAL
        loop_result.shim = shim
        logger.info(
            "Shim held for human approval: recovery=%s, method=%s, severity=%s, mode=%s",
            recovery_id, shim.generation_method, drift_result.severity,
            self._config.mode.value,
        )

    def deploy_approved_shim(
        self, source_id: str, shim_code: str, recovery_id: str,
    ) -> None:
        """S41: deploy a shim a human approved out of PENDING_APPROVAL.

        Mirrors the registration + callback that ``_deploy_shim`` performs, so
        an approved shim becomes active (and rollback-able) exactly like an
        auto-deployed one.
        """
        self._deployed_shims.setdefault(source_id, []).append(shim_code)
        if self._on_shim_deployed:
            try:
                self._on_shim_deployed(source_id, shim_code, recovery_id)
            except Exception as exc:
                # The callback persists the recovery record / registers the
                # route with ShimRouter. If it fails, none of that happened
                # even though the shim ran -- undo the registry entry and
                # re-raise so the caller (the /approve endpoint) does NOT
                # mark the recovery DEPLOYED for a heal that silently didn't
                # take effect.
                self._deployed_shims[source_id].remove(shim_code)
                logger.error(
                    "on_shim_deployed callback failed, approved shim did not "
                    "take effect: recovery=%s, source=%s: %s",
                    recovery_id, source_id, exc,
                )
                raise
        logger.info(
            "Approved shim deployed: recovery=%s, source=%s", recovery_id, source_id,
        )

    # ────────────────────────────────────────────────────────────────
    # S18.1b: deployment helper + evaluator wiring
    # ────────────────────────────────────────────────────────────────

    def _deploy_shim(
        self,
        loop_result: RecoveryLoopResult,
        shim: ShimResult,
        drift_result: DriftDetectionResult,
        recovery_id: str,
        validation: Dict[str, Any],
    ) -> None:
        loop_result.status = RecoveryStatus.DEPLOYED
        loop_result.shim = shim
        shim.deployed = True
        self._deployed_shims.setdefault(
            drift_result.source_id, [],
        ).append(shim.shim_code)

        if self._config.post_heal_validation_batches > 0:
            self._post_deploy_watch[drift_result.source_id] = {
                "drift_type": drift_result.drift_type,
                "batches_seen": 0,
                "shim_code": shim.shim_code,
            }

        if self._on_shim_deployed:
            try:
                self._on_shim_deployed(
                    drift_result.source_id,
                    shim.shim_code,
                    recovery_id,
                )
            except Exception as exc:
                # The callback persists the recovery record / registers the
                # route with ShimRouter. If it raises, that side effect did
                # NOT happen even though the shim already ran in the
                # sandbox -- reporting DEPLOYED here would tell the operator
                # (and post-heal validation) that healing succeeded when
                # nothing was actually wired up, which is exactly how drift
                # keeps getting detected with no recovery record ever
                # appearing. Fail closed: undo the registry entry and mark
                # this attempt FAILED instead.
                logger.error(
                    "on_shim_deployed callback failed, deployment did not "
                    "take effect: recovery=%s, source=%s: %s",
                    recovery_id, drift_result.source_id, exc,
                )
                shim.deployed = False
                self._deployed_shims[drift_result.source_id].remove(shim.shim_code)
                self._post_deploy_watch.pop(drift_result.source_id, None)
                loop_result.status = RecoveryStatus.FAILED
                return

        logger.info(
            "Shim deployed: recovery=%s, post_kl=%s",
            recovery_id, validation.get("post_kl"),
        )

    async def _select_winner_via_evaluator(
        self,
        validated_candidates: List[tuple],
        drift_result: DriftDetectionResult,
        original_batch: BatchPayload,
        loop_result: RecoveryLoopResult,
    ) -> tuple:
        """S18.1b: run CausalRLEvaluator on the collected candidates
        and return (winner_shim, winner_validation) or (None, None).
        """
        from .causal_rl_evaluator import ShimCandidate

        candidates = []
        shim_map: Dict[str, tuple] = {}
        for i, (shim, val) in enumerate(validated_candidates):
            cid = f"candidate_{i}"
            code = shim.shim_code

            def _make_transform(c: str):
                def transform(source_id: str, rows: List[Dict[str, Any]]):
                    return self._sandbox_execute(c, rows)
                return transform

            candidates.append(ShimCandidate(
                candidate_id=cid,
                transform=_make_transform(code),
                source="recovery_loop",
                metadata={"post_kl": val.get("post_kl")},
            ))
            shim_map[cid] = (shim, val)

        try:
            artifact = await self._evaluator.select_winner(
                source_id=drift_result.source_id,
                drift_event=drift_result,
                batch=original_batch,
                candidates=candidates,
            )
            loop_result.evaluation_artifact = {
                "record_id": artifact.record_id,
                "winner_id": artifact.winner_id,
                "selection_rationale": artifact.selection_rationale,
                "candidates": [
                    {"id": c.candidate_id, "improvement": c.improvement}
                    for c in artifact.candidates
                ],
            }
            if artifact.winner_id and artifact.winner_id in shim_map:
                logger.info(
                    "Evaluator selected %s (%s)",
                    artifact.winner_id,
                    artifact.selection_rationale,
                )
                return shim_map[artifact.winner_id]
            logger.warning("Evaluator returned no winner")
        except Exception as exc:
            logger.warning("CausalRLEvaluator failed (non-fatal): %s", exc)

        # Fallback: use the first validated candidate (greedy)
        if validated_candidates:
            logger.info("Falling back to first validated candidate")
            return validated_candidates[0]
        return (None, None)

    # ────────────────────────────────────────────────────────────────
    # Shim management
    # ────────────────────────────────────────────────────────────────

    def get_deployed_shims(self, source_id: str) -> List[str]:
        """Return all deployed shim codes for a source."""
        return self._deployed_shims.get(source_id, [])

    def hydrate_deployed_shims(
        self, shims_by_source: Dict[str, List[str]],
    ) -> int:
        """Repopulate the in-memory shim registry after a restart.

        WHY THIS EXISTS: ``_deployed_shims`` is process-local, and
        ``apply_shims`` is what actually transforms drifted data back to healthy
        on every live batch. After a restart the dict was empty, so apply_shims
        silently returned rows unmodified and the pipeline resumed processing
        drifted data as if nothing were wrong -- no error, no log, no signal. A
        self-healing system that quietly stops healing is worse than one that
        never claimed to, because nothing tells anyone to look.

        The caller supplies the mapping rather than this class querying for it:
        RecoveryLoop deliberately does no session/IO work, so the DB read stays
        in the service layer that already owns sessions.

        Only shims still in DEPLOYED state should be passed in. Rolled-back
        shims are excluded at the query, which is what keeps this from
        resurrecting a transform a human deliberately reverted -- see
        ``/uasr/rollback``, which persists status=ROLLED_BACK.

        Returns the number of shims restored so the caller can log it. That
        count is the operator's only evidence that healing survived the restart,
        which is why it is returned rather than swallowed.
        """
        restored = 0
        for source_id, codes in shims_by_source.items():
            if not codes:
                continue
            self._deployed_shims.setdefault(source_id, []).extend(codes)
            restored += len(codes)
        return restored

    def set_deployed_shims(self, source_id: str, codes: List[str]) -> None:
        """Replace one source's registry with the shared (DB) view of it (BUG-467)."""
        if codes:
            self._deployed_shims[source_id] = list(codes)
        else:
            self._deployed_shims.pop(source_id, None)

    def remove_shim(self, source_id: str, code: str) -> bool:
        """Remove the newest deployed shim of a source with this code."""
        shims = self._deployed_shims.get(source_id, [])
        if code not in shims:
            return False
        del shims[len(shims) - 1 - shims[::-1].index(code)]
        return True

    def rollback_last_shim(self, source_id: str) -> bool:
        """Remove the most recently deployed shim for a source."""
        shims = self._deployed_shims.get(source_id, [])
        if shims:
            shims.pop()
            logger.info("Rolled back last shim for source=%s", source_id)
            return True
        return False

    def watched_shim(self, source_id: str) -> Optional[str]:
        """The shim post-heal validation would revert for ``source_id``."""
        watch = self._post_deploy_watch.get(source_id)
        if watch is not None and watch.get("shim_code") is not None:
            return watch["shim_code"]
        shims = self._deployed_shims.get(source_id)
        return shims[-1] if shims else None

    def check_post_deploy(
        self, source_id: str, drift_result: Optional[DriftDetectionResult],
    ) -> bool:
        """Advance the post-heal validation watch for ``source_id``, if any.

        Call this on every batch AFTER ``apply_shims`` + drift detection have
        already run, so ``drift_result`` reflects the healed data -- this is
        what lets it tell "the fix worked" from "the fix is a no-op" apart.
        No-ops (returns False) when there's no active watch, which is the
        common case: most batches for most sources never had a shim deploy.

        The watch clears the moment the tracked drift_type stops firing (the
        heal worked). If it's still firing after
        ``post_heal_validation_batches`` batches, the shim is reverted via
        the same ``rollback_last_shim`` path ``/uasr/rollback`` uses, and
        this returns True so the caller can log/emit the event -- a bad heal
        must not stay silently permanent.

        v1 scope: only shims deployed via the auto-deploy path (_deploy_shim)
        are watched. A human-approved shim (deploy_approved_shim, S41) was
        already vetted by a person and is deliberately not re-validated here.
        """
        watch = self._post_deploy_watch.get(source_id)
        if watch is None:
            return False

        still_drifting = bool(
            drift_result
            and drift_result.drift_detected
            and drift_result.drift_type == watch["drift_type"]
        )
        if not still_drifting:
            del self._post_deploy_watch[source_id]
            return False

        watch["batches_seen"] += 1
        if watch["batches_seen"] < self._config.post_heal_validation_batches:
            return False

        del self._post_deploy_watch[source_id]
        # BUG-351: revert the shim this watch was started for. pop() took whatever was
        # newest -- e.g. a human-approved shim appended meanwhile -- and left the bad one.
        watched = watch.get("shim_code")
        if watched is None or not self.remove_shim(source_id, watched):
            self.rollback_last_shim(source_id)
        logger.warning(
            "Auto-rollback: source=%s drift_type=%s still detected after %d post-heal batches",
            source_id, watch["drift_type"], watch["batches_seen"],
        )
        return True

    def apply_shims(self, source_id: str, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Apply all deployed shims for a source in order."""
        return self.apply_shims_counted(source_id, rows)[0]

    def apply_shims_counted(
        self, source_id: str, rows: List[Dict[str, Any]],
    ) -> tuple[List[Dict[str, Any]], int, int]:
        """Apply the deployed shims in order; returns (rows, applied, total).

        A shim that raises stops the chain, as before, and the rows transformed so
        far are returned -- but ``applied < total`` now tells the caller, which used
        to have no way to know and reported the batch as healed (BUG-271)."""
        shims = self._deployed_shims.get(source_id, [])
        applied = 0
        for shim_code in shims:
            try:
                rows = self._sandbox_execute(shim_code, rows)
            except Exception as exc:
                logger.error("Shim application failed for source=%s: %s", source_id, exc)
                break
            applied += 1
        return rows, applied, len(shims)

    async def _run_shim_bounded(self, shim_code: str, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        loop = asyncio.get_running_loop()
        return await asyncio.wait_for(
            loop.run_in_executor(_SHIM_EXECUTOR, self._sandbox_execute, shim_code, rows),
            timeout=self._config.sandbox_timeout_seconds,
        )

    async def _apply_one_bounded(
        self, source_id: str, shim_code: str, rows: List[Dict[str, Any]],
    ) -> tuple[List[Dict[str, Any]], bool]:
        """Run one deployed shim with the sandbox time limit (BUG-348).

        Validation was bounded (BUG-259) but every later batch ran the shim with no
        limit, and a shim's runtime depends on its data: one that finished on the
        drifted batch can loop forever on the next (e.g. on Infinity). A shim that
        times out is suspended for this process -- it fails at once on later batches
        instead of tying up another thread each time."""
        if shim_code in self._hung_shims:
            logger.error("Skipping shim for source=%s: it timed out on an earlier batch", source_id)
            return rows, False
        try:
            return await self._run_shim_bounded(shim_code, rows), True
        except asyncio.TimeoutError:
            self._hung_shims.add(shim_code)
            logger.error(
                "Shim for source=%s did not finish within %ss; suspended until restart",
                source_id, self._config.sandbox_timeout_seconds,
            )
            return rows, False
        except Exception as exc:
            logger.error("Shim application failed for source=%s: %s", source_id, exc)
            return rows, False

    async def apply_shims_counted_async(
        self, source_id: str, rows: List[Dict[str, Any]],
    ) -> tuple[List[Dict[str, Any]], int, int]:
        """``apply_shims_counted`` for the live paths: each shim time-limited."""
        shims = list(self._deployed_shims.get(source_id, []))
        applied = 0
        for shim_code in shims:
            rows, ok = await self._apply_one_bounded(source_id, shim_code, rows)
            if not ok:
                break
            applied += 1
        return rows, applied, len(shims)

    def fits_baseline(self, batch: BatchPayload) -> bool:
        """Whether /uasr/heal would find ``batch`` right. Leaves no trace in the detector's state."""
        found = self._detector.detect(batch, record_state=False)
        return not found.drift_detected and self.unexplained_shift(found, batch) is None

    def _standing_verdict(self, before: BatchPayload, after: BatchPayload) -> str:
        """What an approved repair did to a batch: ``applied``, ``skipped``, or ``ended`` (not needed any more)."""
        if after.rows == before.rows or not self.fits_baseline(before):
            return "applied"
        if not self.fits_baseline(after):
            return "ended"
        # Too few rows to tell the two apart: the version nearer to the baseline.
        distance = self._detector.baseline_distance
        return "applied" if distance(before.source_id, after) <= distance(before.source_id, before) else "skipped"

    async def apply_standing_shims(self, batch: BatchPayload) -> StandingRepairs:
        """Run the repairs a person approved for this source on ``batch``, in place and in turn.

        BUG-657: they ran on every batch for ever, so once the vendor had fixed a doubled feed every right
        amount was halved. A repair that makes a right batch wrong is not needed any more: it is undone, and
        listed in ``ended`` for the caller to drop (``end_standing_shims``)."""

        def go_back_to(version: BatchPayload) -> None:
            batch.rows, batch.columns, batch.schema_snapshot = version.rows, version.columns, version.schema_snapshot

        shims = list(self.get_deployed_shims(batch.source_id))
        done = StandingRepairs(due=len(shims))
        sent = None
        for code in shims:
            before = batch.model_copy(deep=True)  # a shim may change its input in place
            sent = sent or before
            rows, ran = await self._apply_one_bounded(batch.source_id, code, batch.rows)
            if not ran:
                go_back_to(before)
                break
            if not isinstance(rows, list) or len(rows) != len(before.rows):
                go_back_to(sent)
                done.wrong_rows = rows
                break
            set_transformed_rows(batch, rows)
            verdict = await asyncio.to_thread(self._standing_verdict, before, batch)
            if verdict == "applied":
                done.applied += 1
                continue
            go_back_to(before)
            done.due -= 1
            if verdict == "ended":
                done.ended.append(code)
        return done

    async def apply_new_shim_async(
        self, source_id: str, shim_code: str, rows: List[Dict[str, Any]],
    ) -> tuple[List[Dict[str, Any]], bool]:
        """``apply_new_shim`` for the live paths, time-limited."""
        return await self._apply_one_bounded(source_id, shim_code, rows)

    def apply_new_shim(
        self, source_id: str, shim_code: str, rows: List[Dict[str, Any]],
    ) -> tuple[List[Dict[str, Any]], bool]:
        """Apply only a just-deployed shim to rows the standing chain already transformed.

        BUG-344: callers used to re-run the whole chain here, so every standing shim
        ran twice (a non-idempotent rescale divided by its factor twice). The new shim
        was validated against the already-shimmed rows, so it alone is what is owed."""
        try:
            return self._sandbox_execute(shim_code, rows), True
        except Exception as exc:
            logger.error("Shim application failed for source=%s: %s", source_id, exc)
            return rows, False
