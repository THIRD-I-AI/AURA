"""
Sprint S18.1 — contract tests for the Wasserstein-Martingale drift
detector wired into the live MAPE-K worker.

Scope (deliberately small)
--------------------------
S18.1 ships the MARTINGALE swap only — the next-tier integrations
(CausalRLEvaluator for shim selection, ShimRouter for pause-less
deployment) are deferred to S18.1b/c. Single integration point per
sprint keeps the review surface clean.

Tier A — pure-Python:

  * Flag OFF (default) → worker uses the classical detector exactly
    as before. The 50 existing test_uasr.py + test_uasr_causal_rl.py
    tests are the regression contract; this file adds the new
    coverage on top.
  * Flag ON, no baseline → falls through to classical detector
    (martingale can't compute a Wasserstein distance without a
    baseline; we must not silently drop the signal).
  * Flag ON, baseline registered, no real drift → martingale stays
    quiet across many batches (false-positive bound holds).
  * Flag ON, baseline registered, real drift injected → martingale
    fires within a bounded number of batches with the expected
    DriftDetectionResult shape.
  * Flag ON, batch has no numeric columns → returns None internally,
    falls through to classical (no crash).
  * Severity escalation flag → MEDIUM (default) vs HIGH (opt-in).
"""
from __future__ import annotations

from typing import Any, Dict, List

import numpy as np
import pytest

from uasr.actuator_agent import SynthesisActuatorAgent
from uasr.mapek_worker import MAPEKConfig, MAPEKWorker
from uasr.models import (
    BatchPayload,
    DiagnosisResult,
    DriftDetectionResult,
    DriftSeverity,
    DriftType,
    RecoveryLoopResult,
    RecoveryStatus,
)


def _make_batch(rows: List[Dict[str, Any]], source_id: str = "test_src") -> BatchPayload:
    cols = sorted({k for r in rows for k in r.keys()})
    return BatchPayload(
        source_id=source_id,
        batch_id="b1",
        columns=cols,
        rows=rows,
        schema_snapshot={c: type(rows[0].get(c)).__name__ for c in cols if rows[0].get(c) is not None},
    )


def _worker(use_martingale: bool, *, alpha: float = 0.001, severity_high: bool = False) -> MAPEKWorker:
    cfg = MAPEKConfig(
        source_id="test_src",
        use_martingale_detector=use_martingale,
        martingale_alpha=alpha,
        martingale_baseline_window=20,  # smaller for tests
        martingale_alarm_severity_high=severity_high,
    )
    return MAPEKWorker(config=cfg)


# ── Flag-OFF backward-compatibility ───────────────────────────────────


def test_flag_off_uses_classical_detector_only() -> None:
    """Default config → no martingale, classical detector path
    unchanged. Smoke test that we don't accidentally activate the
    martingale on opt-out deployments."""
    w = _worker(use_martingale=False)
    assert w._martingale is None
    # Build a tiny batch; classical detector with no baseline returns
    # 'no drift detected' result. No crash, no martingale.
    batch = _make_batch([{"x": 1.0}, {"x": 2.0}])
    result = w._analyze_detect_drift(batch)
    assert result.drift_detected is False


def test_flag_on_initialises_martingale_lazily() -> None:
    """When the flag is on, the WassersteinMartingaleDetector is
    constructed lazily during __init__. Threaded-config matters
    because importing martingale loads numpy."""
    w = _worker(use_martingale=True)
    assert w._martingale is not None
    # Confirm the alpha threaded through.
    assert w._martingale._alpha == pytest.approx(0.001)


# ── Flag-ON behaviour without baseline ────────────────────────────────


def test_flag_on_no_baseline_falls_through_to_classical() -> None:
    """Martingale can't fire without a registered baseline (no way
    to compute Wasserstein distance). The worker must fall through
    to the classical detector — never silently drop the signal."""
    w = _worker(use_martingale=True)
    batch = _make_batch([{"x": float(i)} for i in range(30)])
    # No baseline registered → martingale.update returns False per
    # column → _analyze_martingale returns None → fall-through to
    # classical detector which (also without baseline) reports no
    # drift. Key contract: NO crash, NO martingale-result returned.
    result = w._analyze_detect_drift(batch)
    assert result.drift_detected is False


# ── Flag-ON behaviour with baseline ───────────────────────────────────


@pytest.fixture
def worker_with_baseline() -> MAPEKWorker:
    """Worker with a martingale baseline registered for column 'metric'."""
    w = _worker(use_martingale=True, alpha=0.05)  # looser alpha = faster alarms
    # Seed baseline + warm-up — register a baseline of 100 N(0,1) samples
    # then push 20 batches to clear the baseline_window phase.
    rng = np.random.default_rng(seed=42)
    baseline_samples = rng.standard_normal(100).tolist()
    w._martingale.register_baseline("test_src", {"metric": baseline_samples})
    # Warm up the active phase by pushing on-distribution batches.
    for _ in range(25):
        warm_samples = rng.standard_normal(50).tolist()
        w._martingale.update("test_src", "metric", warm_samples)
    return w


def test_martingale_stays_quiet_under_no_drift(worker_with_baseline: MAPEKWorker) -> None:
    """**Azuma-Hoeffding bound contract**: with no real drift, the
    martingale should NOT fire across many batches. The bound is
    P(any alarm) ≤ α; with α=0.05 and ~30 active-phase batches the
    expected number of alarms is small."""
    rng = np.random.default_rng(seed=123)
    alarm_count = 0
    for _ in range(30):
        # On-distribution samples; martingale should stay below threshold.
        batch_samples = rng.standard_normal(50).tolist()
        batch = _make_batch([{"metric": v} for v in batch_samples])
        result = worker_with_baseline._analyze_detect_drift(batch)
        if (
            result.drift_detected
            and result.drift_vector
            and result.drift_vector.get("detector") == "wasserstein_martingale"
        ):
            alarm_count += 1
    # Allow a small number of false-positives — the bound is per-step,
    # not strictly cumulative. 0-3 across 30 batches is well inside
    # tolerance.
    assert alarm_count <= 3, (
        f"martingale fired {alarm_count} times under no-drift; "
        f"Azuma-Hoeffding bound appears violated"
    )


def test_martingale_fires_under_real_drift(worker_with_baseline: MAPEKWorker) -> None:
    """When the distribution shifts substantially (mean shift = 3σ),
    the martingale MUST fire within a reasonable number of batches.
    Otherwise the detector has no real sensitivity."""
    rng = np.random.default_rng(seed=456)
    fired = False
    for _ in range(20):  # bounded — should fire well before this
        # Shifted by 3σ — large, obvious drift.
        batch_samples = (rng.standard_normal(50) + 3.0).tolist()
        batch = _make_batch([{"metric": v} for v in batch_samples])
        result = worker_with_baseline._analyze_detect_drift(batch)
        if (
            result.drift_detected
            and result.drift_vector
            and result.drift_vector.get("detector") == "wasserstein_martingale"
        ):
            fired = True
            # Verify the result shape matches the DriftDetectionResult
            # the classical detector produces — caller-side branches
            # downstream don't need martingale-specific logic.
            assert result.drift_type == DriftType.STATISTICAL
            assert result.severity == DriftSeverity.MEDIUM
            assert "metric" in result.affected_columns
            assert result.drift_vector["alpha"] == pytest.approx(0.05)
            break
    assert fired, "martingale failed to detect a 3σ mean shift in 20 batches"


def test_martingale_severity_escalates_to_high_when_flag_on() -> None:
    """`martingale_alarm_severity_high=True` escalates the
    DriftDetectionResult.severity from MEDIUM to HIGH. Lets operators
    bypass pause_on_severity gating for any martingale alarm."""
    cfg = MAPEKConfig(
        source_id="test_src",
        use_martingale_detector=True,
        martingale_alpha=0.05,
        martingale_baseline_window=20,
        martingale_alarm_severity_high=True,
    )
    w = MAPEKWorker(config=cfg)
    rng = np.random.default_rng(seed=42)
    w._martingale.register_baseline("test_src", {"metric": rng.standard_normal(100).tolist()})
    for _ in range(25):
        w._martingale.update("test_src", "metric", rng.standard_normal(50).tolist())

    for _ in range(20):
        batch_samples = (rng.standard_normal(50) + 3.0).tolist()
        batch = _make_batch([{"metric": v} for v in batch_samples])
        result = w._analyze_detect_drift(batch)
        if (
            result.drift_detected
            and result.drift_vector
            and result.drift_vector.get("detector") == "wasserstein_martingale"
        ):
            assert result.severity == DriftSeverity.HIGH
            return
    pytest.fail("martingale failed to fire — can't verify severity escalation")


# ── Edge cases ────────────────────────────────────────────────────────


def test_batch_with_no_numeric_columns_falls_through(worker_with_baseline: MAPEKWorker) -> None:
    """If a batch contains only string / dict / None values, the
    martingale path has nothing to compute. Must fall through to the
    classical detector (which can still report schema drift, embedding
    drift, etc.) — never crash."""
    # All-string batch.
    batch = _make_batch([{"label": "x"}, {"label": "y"}])
    result = worker_with_baseline._analyze_detect_drift(batch)
    # Classical detector returns no-drift because the baseline isn't
    # registered for "label" either. Key contract: NO crash.
    assert result.drift_detected is False


def test_martingale_skips_columns_without_baseline(worker_with_baseline: MAPEKWorker) -> None:
    """A batch with both a baselined column AND an un-baselined column
    only evaluates the baselined one. The un-baselined column doesn't
    crash the detector — the martingale.update fail-open behaviour
    handles it."""
    rng = np.random.default_rng(seed=42)
    # Should not raise; should run successfully across many batches.
    for _ in range(15):
        rows = [
            {"metric": float(rng.standard_normal() + 3.0), "stranger": rng.uniform()}
            for _ in range(50)
        ]
        batch = _make_batch(rows)
        result = worker_with_baseline._analyze_detect_drift(batch)
        # Don't assert anything about whether/when it fires — the test
        # is "doesn't crash on un-baselined columns in mixed batches."
        assert result is not None


def test_martingale_diagnostics_observable_post_update(worker_with_baseline: MAPEKWorker) -> None:
    """After running the worker's analyze step, the per-column
    diagnostics surface (step count, last distance, martingale value)
    should be available for the operator card. Verifies the wiring
    keeps the diagnostics endpoint useful."""
    rng = np.random.default_rng(seed=789)
    rows = [{"metric": v} for v in rng.standard_normal(50)]
    worker_with_baseline._analyze_detect_drift(_make_batch(rows))
    diag = worker_with_baseline._martingale.diagnostics("test_src", "metric")
    assert "step" in diag
    assert diag["step"] > 0
    assert "martingale" in diag


# ── BUG-033 regression: martingale drift must produce a real shim, not a
#    vacuous no-op pass-through ──────────────────────────────────────────


def test_martingale_rescale_drift_produces_col_stats_and_real_shim() -> None:
    """A unit-scale-bug batch (values inflated x100) caught by the martingale
    detector must populate drift_vector['col_stats'] so the actuator's
    deterministic rescale heal (SynthesisActuatorAgent._statistical_shim) can
    build a shim that actually divides the column back to baseline units —
    not a no-op pass-through that gets committed as generation_method=
    'template' and auto-deploys with zero rows changed."""
    w = _worker(use_martingale=True, alpha=0.05)
    rng = np.random.default_rng(seed=7)
    baseline_samples = (rng.standard_normal(100) * 5 + 100).tolist()  # N(100, 5)
    w._martingale.register_baseline("test_src", {"metric": baseline_samples})
    for _ in range(25):
        warm = (rng.standard_normal(50) * 5 + 100).tolist()
        w._martingale.update("test_src", "metric", warm)

    result = None
    for _ in range(20):
        # Unit bug: values inflated x100 (e.g. cents mislabelled as dollars).
        batch_samples = ((rng.standard_normal(50) * 5 + 100) * 100).tolist()
        batch = _make_batch([{"metric": v} for v in batch_samples])
        r = w._analyze_detect_drift(batch)
        if (
            r.drift_detected
            and r.drift_vector
            and r.drift_vector.get("detector") == "wasserstein_martingale"
        ):
            result = r
            break
    assert result is not None, "martingale failed to fire on x100 unit-bug drift"

    col_stats = result.drift_vector.get("col_stats", {})
    assert "metric" in col_stats, "col_stats must be populated for every alarmed column"
    cs = col_stats["metric"]
    assert cs["baseline_mean"] == pytest.approx(100.0, abs=5)
    assert cs["baseline_std"] > 0
    assert cs["batch_mean"] == pytest.approx(cs["baseline_mean"] * 100, rel=0.15)
    assert result.drift_vector.get("affected_columns") == ["metric"]

    actuator = SynthesisActuatorAgent.__new__(SynthesisActuatorAgent)
    diag = DiagnosisResult(drift_event_id="e1", root_cause="martingale rescale drift")
    shim_code = actuator._statistical_shim(result.drift_vector, diag)

    assert shim_code is not None, (
        "actuator produced no shim for a col_stats-backed rescale drift"
    )
    assert "Unit Rescale" in shim_code, (
        f"expected the deterministic rescale template, got:\n{shim_code}"
    )

    ns: dict = {}
    exec(compile(shim_code, "<shim>", "exec"), ns)  # noqa: S102
    fn = ns["transform"]
    out = fn([{"metric": 10000.0}])
    assert out[0]["metric"] == pytest.approx(100.0), (
        "rescale shim must actually transform the affected column, "
        "not pass it through unchanged"
    )


def test_martingale_non_rescalable_drift_falls_through_to_llm_not_noop() -> None:
    """A martingale alarm with col_stats populated but no clean rescale
    factor (a real distributional shift, not a unit bug) must NOT fall into
    the old vacuous 'log and pass through' branch and auto-deploy as
    generation_method='template'. `_template_shim` must return None so
    `SynthesisActuatorAgent._run` falls through to LLM/fallback generation
    instead."""
    drift_vector = {
        "detector": "wasserstein_martingale",
        "alpha": 0.05,
        "alarms": ["metric"],
        "affected_columns": ["metric"],
        "max_wasserstein_1": 3.1,
        "col_stats": {
            "metric": {
                "baseline_mean": 100.0,
                "batch_mean": 106.0,  # ratio 1.06 — not close to any rescale candidate
                "baseline_std": 5.0,
            },
        },
    }
    actuator = SynthesisActuatorAgent.__new__(SynthesisActuatorAgent)
    diag = DiagnosisResult(drift_event_id="e2", root_cause="martingale drift, no rescale")

    shim_code = actuator._template_shim("statistical", drift_vector, diag)

    assert shim_code is None, (
        "a non-rescalable martingale drift must not produce a template shim "
        "(it would be a no-op pass-through that vacuously passes validation)"
    )


# ── DSR-009: baseline registration was never wired anywhere ────────────
#
# Before this fix, use_martingale_detector=True constructed a live
# detector but nothing in production code ever called its
# register_baseline() -- every test above works only because it calls
# w._martingale.register_baseline(...) directly as test setup. These
# tests instead exercise the actual production call sites
# (_knowledge_update) to confirm the wiring gap is closed.


@pytest.mark.asyncio
async def test_knowledge_update_registers_martingale_baseline_on_deployed_heal() -> None:
    """A confirmed-healed batch (recovery.status == DEPLOYED,
    batch_healed=True) must re-baseline the martingale channel, not just
    the classical detector. Before DSR-009 this call didn't exist at all
    -- baseline_stats would stay (None, None) forever."""
    w = _worker(use_martingale=True)
    assert w._martingale.baseline_stats("test_src", "metric") == (None, None)

    batch = _make_batch(
        [{"metric": float(i)} for i in range(30)], source_id="test_src",
    )
    drift = DriftDetectionResult(source_id="test_src", batch_id="b1", drift_detected=True)
    recovery = RecoveryLoopResult(
        drift_event_id="e1", recovery_id="r1", status=RecoveryStatus.DEPLOYED,
    )

    await w._knowledge_update(batch, drift, recovery, batch_healed=True)

    mean, std = w._martingale.baseline_stats("test_src", "metric")
    assert mean is not None, (
        "martingale baseline was not registered by _knowledge_update -- "
        "the channel would stay a permanent no-op even with the flag on"
    )
    assert mean == pytest.approx(sum(range(30)) / 30)


@pytest.mark.asyncio
async def test_knowledge_update_does_not_register_martingale_baseline_without_flag() -> None:
    """No martingale detector constructed when the flag is off -- the new
    _register_martingale_baseline call must no-op cleanly (self._martingale
    is None), not raise."""
    w = _worker(use_martingale=False)
    batch = _make_batch([{"metric": 1.0}], source_id="test_src")
    drift = DriftDetectionResult(source_id="test_src", batch_id="b1", drift_detected=True)
    recovery = RecoveryLoopResult(
        drift_event_id="e1", recovery_id="r1", status=RecoveryStatus.DEPLOYED,
    )
    await w._knowledge_update(batch, drift, recovery, batch_healed=True)  # must not raise
    assert w._martingale is None


def test_manual_baseline_endpoint_registers_martingale(uasr_db, monkeypatch) -> None:
    """DSR-009: /uasr/baseline is the other place a baseline can be
    registered (outside the Kafka/mapek_worker batch loop). It must also
    reach the martingale channel when a worker with the flag on exists."""
    import asyncio as _asyncio

    import uasr.service as service_module
    from uasr.service import BaselineRequest

    w = _worker(use_martingale=True)
    monkeypatch.setattr(service_module, "_mapek_worker", w)

    req = BaselineRequest(
        source_id="test_src",
        rows=[{"metric": float(i)} for i in range(30)],
    )
    _asyncio.run(service_module.register_baseline(req, _anonymous_request()))

    mean, std = w._martingale.baseline_stats("test_src", "metric")
    assert mean is not None, (
        "POST /uasr/baseline did not reach the martingale channel"
    )


def _anonymous_request():
    """A request with no authenticated principal: UASR applies no tenant scoping to it."""
    from starlette.requests import Request

    return Request({"type": "http", "headers": []})
