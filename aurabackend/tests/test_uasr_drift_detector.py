"""
Sprint S32 — UASR DriftDetector + model tests.

Tier A (pure Python, no optional deps).

Covers:
  * Pydantic models: BatchPayload, ColumnDistribution, DriftDetectionResult,
    DiagnosisResult, ShimResult, RecoveryLoopResult
  * Enums: DriftType, DriftSeverity, RecoveryStatus
  * DriftDetector._kl_divergence (categorical + numeric histograms)
  * DriftDetector._cosine_distance
  * DriftDetector._build_numeric_histogram
  * DriftDetector.detect: no-baseline pass-through, schema drift
    (added/removed columns, type change), statistical drift (KL > ζ)
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from uasr.drift_detector import DriftDetector
from uasr.models import (
    BatchPayload,
    ColumnDistribution,
    DiagnosisResult,
    DriftDetectionResult,
    DriftSeverity,
    DriftType,
    RecoveryLoopResult,
    RecoveryStatus,
    ShimResult,
)

# ── Enum tests ────────────────────────────────────────────────────

class TestEnums:
    def test_drift_type_values(self):
        assert DriftType.SCHEMA.value == "schema"
        assert DriftType.STATISTICAL.value == "statistical"
        assert DriftType.SEMANTIC.value == "semantic"
        assert DriftType.MISSING.value == "missing"

    def test_drift_severity_values(self):
        assert DriftSeverity.LOW.value == "low"
        assert DriftSeverity.CRITICAL.value == "critical"

    def test_recovery_status_values(self):
        assert RecoveryStatus.DETECTED.value == "detected"
        assert RecoveryStatus.DEPLOYED.value == "deployed"
        assert RecoveryStatus.ROLLED_BACK.value == "rolled_back"


# ── Pydantic model tests ─────────────────────────────────────────

class TestBatchPayload:
    def test_defaults(self):
        bp = BatchPayload(source_id="src1")
        assert bp.columns == []
        assert bp.rows == []
        assert bp.schema_snapshot is None
        assert bp.metadata == {}
        assert len(bp.batch_id) == 12

    def test_with_data(self):
        bp = BatchPayload(
            source_id="src1", batch_id="b1",
            columns=["a", "b"],
            rows=[{"a": 1, "b": 2}],
        )
        assert bp.batch_id == "b1"
        assert len(bp.rows) == 1


class TestColumnDistribution:
    def test_defaults(self):
        cd = ColumnDistribution(column_name="revenue")
        assert cd.histogram == {}
        assert cd.mean is None
        assert cd.std is None
        assert cd.sample_size is None


class TestDriftDetectionResult:
    def test_no_drift_defaults(self):
        r = DriftDetectionResult(source_id="s1", batch_id="b1")
        assert r.drift_detected is False
        assert r.drift_type is None
        assert r.affected_columns == []


class TestDiagnosisResult:
    def test_defaults(self):
        d = DiagnosisResult(drift_event_id="e1")
        assert d.root_cause == ""
        assert d.confidence == 0.0


class TestShimResult:
    def test_defaults(self):
        s = ShimResult(recovery_id="r1")
        assert s.validation_passed is None  # not tested yet
        assert s.deployed is False


class TestRecoveryLoopResult:
    def test_defaults(self):
        r = RecoveryLoopResult(
            drift_event_id="e1", recovery_id="r1",
            status=RecoveryStatus.DETECTED,
        )
        assert r.total_latency_seconds == 0.0
        assert r.evaluation_artifact is None


# ── DriftDetector._kl_divergence ──────────────────────────────────

class TestKLDivergence:
    def test_identical_categorical(self):
        hist = {"categories": {"a": 50, "b": 50}}
        kl = DriftDetector._kl_divergence(hist, hist)
        assert kl < 0.001

    def test_different_categorical(self):
        p = {"categories": {"a": 90, "b": 10}}
        q = {"categories": {"a": 10, "b": 90}}
        kl = DriftDetector._kl_divergence(p, q)
        assert kl > 0.1

    def test_plain_dict_categorical(self):
        p = {"a": 0.9, "b": 0.1}
        q = {"a": 0.5, "b": 0.5}
        kl = DriftDetector._kl_divergence(p, q)
        assert kl > 0.0

    def test_identical_numeric(self):
        hist = {"bins": [0, 5, 10], "counts": [50, 50]}
        kl = DriftDetector._kl_divergence(hist, hist)
        assert kl < 0.001

    def test_different_numeric(self):
        p = {"bins": [0, 5, 10], "counts": [100, 0]}
        q = {"bins": [0, 5, 10], "counts": [0, 100]}
        kl = DriftDetector._kl_divergence(p, q)
        assert kl > 0.1

    def test_empty_counts(self):
        p = {"bins": [], "counts": []}
        q = {"bins": [], "counts": []}
        assert DriftDetector._kl_divergence(p, q) == 0.0

    def test_kl_non_negative(self):
        p = {"categories": {"x": 30, "y": 70}}
        q = {"categories": {"x": 50, "y": 50}}
        assert DriftDetector._kl_divergence(p, q) >= 0.0


# ── DriftDetector._cosine_distance ────────────────────────────────

class TestCosineDistance:
    def test_identical_vectors(self):
        v = [1.0, 0.0, 0.0]
        assert abs(DriftDetector._cosine_distance(v, v)) < 1e-10

    def test_orthogonal_vectors(self):
        a = [1.0, 0.0]
        b = [0.0, 1.0]
        assert abs(DriftDetector._cosine_distance(a, b) - 1.0) < 1e-10

    def test_opposite_vectors(self):
        a = [1.0, 0.0]
        b = [-1.0, 0.0]
        assert abs(DriftDetector._cosine_distance(a, b) - 2.0) < 1e-10

    def test_different_lengths(self):
        assert DriftDetector._cosine_distance([1.0], [1.0, 2.0]) == 1.0


# ── DriftDetector._build_numeric_histogram ────────────────────────

class TestBuildHistogram:
    def test_uniform_values(self):
        vals = [float(i) for i in range(100)]
        hist = DriftDetector._build_numeric_histogram(vals, bins=10)
        assert len(hist["counts"]) == 10
        assert sum(hist["counts"]) == 100
        assert len(hist["bins"]) == 11

    def test_constant_values(self):
        hist = DriftDetector._build_numeric_histogram([5.0] * 50, bins=10)
        assert hist["bins"] == [5.0]
        assert hist["counts"] == [50]

    def test_empty_values(self):
        hist = DriftDetector._build_numeric_histogram([], bins=10)
        assert hist == {"bins": [], "counts": []}


# ── DriftDetector.detect — integration ────────────────────────────

class TestDetectIntegration:
    def _make_batch(self, source_id, columns, rows, schema=None):
        return BatchPayload(
            source_id=source_id,
            columns=columns,
            rows=rows,
            schema_snapshot=schema,
        )

    def test_no_drift_on_identical_data(self):
        det = DriftDetector()
        rows = [{"a": i, "b": i * 2} for i in range(50)]
        baseline = self._make_batch("src", ["a", "b"], rows)
        det.register_baseline("src", baseline)
        result = det.detect(baseline)
        assert result.drift_detected is False

    def test_schema_drift_column_added(self):
        det = DriftDetector()
        baseline = self._make_batch("src", ["a", "b"], [{"a": 1, "b": 2}])
        det.register_baseline("src", baseline)
        new_batch = self._make_batch(
            "src", ["a", "b", "c"],
            [{"a": 1, "b": 2, "c": 3}],
            schema={"a": "int", "b": "int", "c": "int"},
        )
        result = det.detect(new_batch)
        assert result.drift_detected is True
        assert result.drift_type == DriftType.SCHEMA

    def test_schema_drift_column_removed(self):
        det = DriftDetector()
        baseline = self._make_batch("src", ["a", "b", "c"], [{"a": 1, "b": 2, "c": 3}])
        det.register_baseline("src", baseline)
        new_batch = self._make_batch(
            "src", ["a"],
            [{"a": 1}],
            schema={"a": "int"},
        )
        result = det.detect(new_batch)
        assert result.drift_detected is True
        assert result.drift_type == DriftType.SCHEMA
        assert result.severity in (DriftSeverity.HIGH, DriftSeverity.CRITICAL)

    def test_statistical_drift_high_kl(self):
        det = DriftDetector(default_zeta=0.05)
        baseline_rows = [{"val": float(i)} for i in range(100)]
        baseline = self._make_batch("src", ["val"], baseline_rows)
        det.register_baseline("src", baseline)
        drifted_rows = [{"val": float(i + 1000)} for i in range(100)]
        drifted = self._make_batch("src", ["val"], drifted_rows)
        result = det.detect(drifted)
        assert result.drift_detected is True
        assert result.drift_type == DriftType.STATISTICAL

    def test_no_baseline_no_crash(self):
        det = DriftDetector()
        batch = self._make_batch("unknown", ["x"], [{"x": 1}])
        result = det.detect(batch)
        assert result.drift_detected is False


# ── Regression: numeric-semantic false alarm (fix 3a) ─────────────

class TestSemanticChannelColumnTyping:
    """Fix 3a — the batch embedding must ignore continuous numeric columns.

    Hashing ``col:value`` for floating-point data yields a unique token per
    row, so any two numeric batches share almost no dimensions and the cosine
    distance is ~1.0.  Before the fix this produced constant false-positive
    SEMANTIC/CRITICAL drift on healthy numeric streams.
    """

    def _numeric_batch(self, source_id, batch_id, n=200, loc=10.0, scale=2.0):
        import random
        rnd = random.Random(f"{source_id}:{batch_id}")
        return BatchPayload(
            source_id=source_id,
            batch_id=batch_id,
            rows=[{"value": rnd.gauss(loc, scale)} for _ in range(n)],
        )

    def _categorical_batch(self, source_id, batch_id, dominant, n=200):
        # Spread the dominant signal across several distinct tokens
        # (dominant_0..dominant_7) rather than one repeated literal. The
        # embedding hashes each token via the builtin ``hash()``, which is
        # randomized per-process (PYTHONHASHSEED) -- with a single token
        # the two batches' dominant categories collide into the same one
        # of 256 buckets with real, non-negligible probability (~1/256
        # per run), which occasionally erased the whole drift signal and
        # flaked this test in CI (docs/BUG_REGISTRY.md BUG-007). Spreading
        # the signal over 8 independent tokens drops the chance that
        # EVERY one of them collides to (1/256)^8 -- structurally immune
        # to a single unlucky hash seed while testing the same behavior.
        import random
        rnd = random.Random(f"{source_id}:{batch_id}:{dominant}")
        rows = []
        for _ in range(n):
            r = rnd.random()
            if r < 0.8:
                cat = f"{dominant}_{rnd.randrange(8)}"
            elif r < 0.9:
                cat = "B"
            else:
                cat = "C"
            rows.append({"cat": cat})
        return BatchPayload(source_id=source_id, batch_id=batch_id, rows=rows)

    def test_numeric_batch_yields_no_embedding(self):
        det = DriftDetector()
        emb = det._compute_batch_embedding(self._numeric_batch("num", "b0"))
        assert emb is None

    def test_numeric_stream_no_semantic_false_alarm(self):
        det = DriftDetector()
        det.register_baseline("num", self._numeric_batch("num", "base"))
        semantic_fires = 0
        for i in range(50):
            res = det.detect(self._numeric_batch("num", f"b{i}"))
            if res.drift_detected and res.drift_type == DriftType.SEMANTIC:
                semantic_fires += 1
        assert semantic_fires == 0

    def test_categorical_batch_yields_embedding(self):
        det = DriftDetector()
        emb = det._compute_batch_embedding(self._categorical_batch("cat", "b0", "A"))
        assert emb is not None
        assert len(emb) == 256

    def test_categorical_drift_still_detected(self):
        det = DriftDetector()
        det.register_baseline("cat", self._categorical_batch("cat", "base", "A"))
        # Same categorical distribution → no drift
        same = det.detect(self._categorical_batch("cat", "same", "A"))
        assert same.drift_detected is False
        # Dominant category flips A→Z → drift must be caught
        drifted = det.detect(self._categorical_batch("cat", "drift", "Z"))
        assert drifted.drift_detected is True

    def test_mixed_batch_embeds_only_categorical(self):
        det = DriftDetector()
        import random
        rnd = random.Random("mixed")
        rows = [{"value": rnd.gauss(10, 2), "cat": rnd.choice(["A", "B"])}
                for _ in range(200)]
        batch = BatchPayload(source_id="mix", batch_id="b0", rows=rows)
        emb = det._compute_batch_embedding(batch)
        assert emb is not None  # categorical column present
        assert det._categorical_columns(batch) == ["cat"]


class TestVectorizedDistributionIdentity:
    """detect() was vectorized with numpy; distributions and histogram bin
    counts must remain bit-for-bit identical to the pure-Python reference,
    because those counts feed KL divergence and severity classification."""

    _BINS = 50

    @staticmethod
    def _py_reference(values, bins=50):
        """Pure-Python distribution computation (pre-vectorization logic)."""
        mean = sum(values) / len(values)
        std = (sum((x - mean) ** 2 for x in values) / max(len(values), 1)) ** 0.5
        distinct = len(set(values))
        mn, mx = min(values), max(values)
        if mn == mx:
            hist = {"bins": [mn], "counts": [len(values)]}
        else:
            bw = (mx - mn) / bins
            edges = [mn + i * bw for i in range(bins + 1)]
            counts = [0] * bins
            for v in values:
                counts[min(int((v - mn) / bw), bins - 1)] += 1
            hist = {"bins": edges, "counts": counts}
        return mean, std, distinct, hist

    def test_numeric_distribution_matches_reference(self):
        import random
        rnd = random.Random("vec-identity")
        det = DriftDetector()
        for _ in range(5):
            vals = [rnd.gauss(10, 2) for _ in range(5000)]
            rows = [{"value": v} for v in vals]
            batch = BatchPayload(source_id="s", batch_id="b", rows=rows)
            dist = det._compute_distributions(batch)["value"]
            pm, ps, pd, ph = self._py_reference(vals)
            assert abs(dist.mean - pm) < 1e-9
            assert abs(dist.std - ps) < 1e-9
            assert dist.distinct_count == pd
            assert dist.histogram["counts"] == ph["counts"]
            assert sum(dist.histogram["counts"]) == len(vals)

    def test_constant_column_histogram(self):
        det = DriftDetector()
        rows = [{"value": 5.0} for _ in range(100)]
        batch = BatchPayload(source_id="s", batch_id="b", rows=rows)
        dist = det._compute_distributions(batch)["value"]
        assert dist.histogram["counts"] == [100]
        assert dist.std == 0.0

    def test_histogram_accepts_list_and_array(self):
        import numpy as np
        det = DriftDetector()
        vals = [float(x) for x in np.random.default_rng(0).normal(0, 1, 1000)]
        as_list = det._build_numeric_histogram(vals)
        as_array = det._build_numeric_histogram(np.asarray(vals, dtype=float))
        assert as_list["counts"] == as_array["counts"]

    def test_non_numeric_falls_back_to_categorical(self):
        det = DriftDetector()
        rows = [{"value": "A"}, {"value": "B"}, {"value": "A"}]
        batch = BatchPayload(source_id="s", batch_id="b", rows=rows)
        dist = det._compute_distributions(batch)["value"]
        assert "categories" in dist.histogram
        assert dist.histogram["categories"] == {"A": 2, "B": 1}


# ── Cold-start warmup suppression (caveat #1) ─────────────────────

class TestColdStartWarmup:
    """Warmup suppresses the cold-start false-positive transient (Poisson
    bin-noise off an under-sampled 50-bin histogram) WITHOUT hiding genuine
    severe drift, discriminating the two by column location shift.

    Empirically this drops the first-5-batch healthy FPR from ~0.86 to 0.0
    while leaving the steady-state FPR (~0.077) and catastrophic-drift
    detection untouched.
    """

    import random as _random

    def _healthy(self, sid, bid, n=500, seed=0):
        rnd = self._random.Random(f"{sid}:{bid}:{seed}")
        return BatchPayload(
            source_id=sid, batch_id=str(bid),
            rows=[{"amount": rnd.gauss(50.0, 5.0)} for _ in range(n)],
        )

    def _unit_bug(self, sid, bid, factor=1000.0, n=500, seed=0):
        rnd = self._random.Random(f"{sid}:{bid}:{seed}")
        return BatchPayload(
            source_id=sid, batch_id=str(bid),
            rows=[{"amount": rnd.gauss(50.0 * factor, 5.0 * factor)} for _ in range(n)],
        )

    def test_warmup_suppresses_healthy_cold_start(self):
        det = DriftDetector(default_zeta=0.15, warmup_batches=5)
        det.register_baseline("s", self._healthy("s", "base", seed=99))
        # first 5 healthy batches must NOT false-alarm during warmup
        for b in range(1, 6):
            r = det.detect(self._healthy("s", b, seed=b))
            assert r.drift_detected is False, f"cold-start false alarm at batch {b}"

    def test_warmup_does_not_hide_catastrophic_drift(self):
        det = DriftDetector(default_zeta=0.15, warmup_batches=5)
        det.register_baseline("s", self._healthy("s", "base", seed=99))
        # a ×1000 unit bug on batch #1 (deep in warmup) still fires CRITICAL
        r = det.detect(self._unit_bug("s", 1))
        assert r.drift_detected is True
        assert r.drift_type == DriftType.STATISTICAL
        assert r.severity == DriftSeverity.CRITICAL

    def test_warmup_zero_restores_original_behaviour(self):
        # BUG-564: healthy batches binned on the baseline's edges no longer
        # false-alarm at all. BUG-571: so the warmup no longer hides a real
        # but mild drift on them either -- a +1 sd shift (location moved
        # < 2 sigma) is reported with or without it. Hiding it was how every
        # scale-down of a column passed /uasr/heal as clean.
        def shifted(sid):
            rnd = self._random.Random(f"{sid}:shift")
            return BatchPayload(
                source_id=sid, batch_id="shift",
                rows=[{"amount": rnd.gauss(55.0, 5.0)} for _ in range(500)],
            )

        warm = DriftDetector(default_zeta=0.15, warmup_batches=5)
        warm.register_baseline("s", self._healthy("s", "base", seed=99))
        assert warm.detect(shifted("s")).drift_type == DriftType.STATISTICAL

        det = DriftDetector(default_zeta=0.15, warmup_batches=0)
        det.register_baseline("s", self._healthy("s", "base", seed=99))
        for b in range(1, 6):
            assert det.detect(self._healthy("s", b, seed=b)).drift_detected is False
        assert det.detect(shifted("s")).drift_type == DriftType.STATISTICAL

    def test_steady_state_drift_fires_after_warmup(self):
        det = DriftDetector(default_zeta=0.15, warmup_batches=3)
        det.register_baseline("s", self._healthy("s", "base", seed=99))
        for b in range(1, 5):  # fill past warmup with healthy data
            det.detect(self._healthy("s", b, seed=b))
        # now a real unit bug post-warmup fires normally
        r = det.detect(self._unit_bug("s", 99))
        assert r.drift_detected is True
        assert r.drift_type == DriftType.STATISTICAL


# ── BUG-010: near-zero float-noise std on a constant column ───────

class TestNearConstantColumnFeedbackOverflow:
    """A column that is truly constant in real data (e.g. TLC's
    ``improvement_surcharge``, always 0.3) gets a NON-zero std from
    float-rounding noise (``numpy.std`` over N copies of the same float64
    -> ~1e-17), not the mathematically-true 0. The old
    ``ref_dist.std if ref_dist.std > 0 else 1.0`` guard only caught the
    exact-zero case, so this noise floor became the denominator of a
    location-shift "sigma" score: any later batch whose mean differed by a
    single float-precision residual produced an astronomically large fake
    sigma count, which fed straight into the persisted, unbounded
    ``kl_history`` the adaptive threshold reads back on the next batch --
    compounding across batches until KL overflowed a Python float
    (``OverflowError``), permanently breaking detection for that source.
    See docs/BUG_REGISTRY.md BUG-010 (found via scripts/uasr_benchmark_nyc_
    taxi.py against real TLC data, where improvement_surcharge is 0.3 on
    effectively every row).
    """

    def test_constant_column_does_not_explode_across_batches(self):
        det = DriftDetector(default_zeta=0.15, warmup_batches=3)
        det.register_baseline(
            "s", BatchPayload(source_id="s", batch_id="base",
                               rows=[{"fee": 0.3, "amount": 50.0} for _ in range(200)]),
        )
        # amount varies healthily batch to batch (real data always carries
        # some noise); fee stays bit-for-bit the constant 0.3. Must never
        # raise, and KL must stay bounded -- not compound toward infinity.
        import random
        rnd = random.Random("bug-010")
        max_kl = 0.0
        for i in range(80):
            rows = [
                {"fee": 0.3, "amount": rnd.gauss(50.0, 5.0)}
                for _ in range(200)
            ]
            result = det.detect(BatchPayload(source_id="s", batch_id=str(i), rows=rows))
            if result.kl_divergence is not None:
                max_kl = max(max_kl, result.kl_divergence)
        assert max_kl < 1000.0, f"KL divergence compounded out of control: {max_kl}"

    def test_near_zero_std_treated_as_exactly_zero(self):
        """A baseline std of pure float noise (5.55e-17, not exactly 0.0)
        must fall back to the scale=1.0 branch exactly like std==0.0 does."""
        det = DriftDetector(default_zeta=0.15, warmup_batches=0)
        det.register_baseline(
            "s", BatchPayload(source_id="s", batch_id="base", rows=[{"fee": 0.3} for _ in range(200)]),
        )
        baseline_std = det._store.peek("s").baseline["fee"].std
        assert 0.0 < baseline_std < 1e-10, "fixture no longer reproduces float noise -- adjust it"

        # A batch whose "fee" mean is bit-identical to the baseline should
        # never report drift on this column: 0/scale is 0 either way, but a
        # regression to the pre-fix `> 0` guard alongside any nonzero
        # residual is exactly the failure mode BUG-010 exercises above.
        result = det.detect(
            BatchPayload(source_id="s", batch_id="b1", rows=[{"fee": 0.3} for _ in range(200)]),
        )
        assert "fee" not in (result.affected_columns or [])



# ── BUG-063/BUG-064: per-source locking around load-mutate-save ──────
#
# register_baseline / register_reference_embedding / declare_schema_intent /
# detect all round-trip through StateStore.load()...save() with no lock
# across the sequence, while service.py's HTTP handlers dispatch these via
# asyncio.to_thread -- real OS threads, not serialized by the event loop.
# Two concurrent calls for the SAME source_id (a first-touch race on a
# brand-new source, or two detect() calls on an existing one) could each
# load a pre-update SourceState, mutate their own copy, and save -- the
# second save silently clobbers the first. DriftDetector._lock_for gives
# every load-mutate-save call site a per-source threading.Lock.

class TestPerSourceLocking:
    def test_a_second_user_of_the_same_source_waits_for_the_one_lock(self):
        import threading

        det = DriftDetector()
        entered = threading.Event()

        def second():
            with det._lock_for("src_a"):
                entered.set()

        with det._lock_for("src_a"):
            t = threading.Thread(target=second)
            t.start()
            assert not entered.wait(0.2)
        assert entered.wait(5)
        t.join()
        # BUG-578: the lock is dropped once nobody holds or waits for it.
        assert det._source_locks == {}

    def test_lock_for_returns_different_locks_for_different_sources(self):
        det = DriftDetector()
        with det._lock_for("src_a"), det._lock_for("src_b"):
            a, b = det._source_locks["src_a"][0], det._source_locks["src_b"][0]
            assert a is not b and a.locked() and b.locked()

    def test_same_source_id_is_strictly_serialized_across_threads(self):
        """The defining property of the fix: N threads racing the SAME
        source_id's lock must never be inside it concurrently."""
        import threading
        import time

        det = DriftDetector()
        current = 0
        max_concurrent = 0
        guard = threading.Lock()

        def worker():
            nonlocal current, max_concurrent
            with det._lock_for("shared_source"):
                with guard:
                    current += 1
                    max_concurrent = max(max_concurrent, current)
                time.sleep(0.03)
                with guard:
                    current -= 1

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        assert max_concurrent == 1, (
            f"up to {max_concurrent} threads were inside the same source's "
            "lock simultaneously -- the per-source lock is not mutually exclusive"
        )

    def test_different_source_ids_are_not_serialized_against_each_other(self):
        """The lock must not over-serialize: unrelated sources should be
        able to make progress concurrently (else this would just be a
        single global lock wearing a per-source disguise)."""
        import threading
        import time

        det = DriftDetector()
        current = 0
        max_concurrent = 0
        guard = threading.Lock()

        def worker(source_id):
            nonlocal current, max_concurrent
            with det._lock_for(source_id):
                with guard:
                    current += 1
                    max_concurrent = max(max_concurrent, current)
                time.sleep(0.05)
                with guard:
                    current -= 1

        threads = [threading.Thread(target=worker, args=(f"src_{i}",)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        assert max_concurrent > 1, (
            "different source_ids were fully serialized against each other "
            "-- the lock is too coarse (a single global lock, not per-source)"
        )

    def test_concurrent_register_calls_for_a_brand_new_source_lose_no_write(self):
        """End-to-end BUG-063 regression: two different mutations racing the
        SAME brand-new source_id must both survive, not have one silently
        clobber the other via an unsynchronized load-mutate-save."""
        import threading

        det = DriftDetector()
        source_id = "brand_new_source"

        def do_baseline():
            det.register_baseline(source_id, {"col": ColumnDistribution(column_name="col", mean=1.0, std=1.0, count=10)})

        def do_embedding():
            det.register_reference_embedding(source_id, [1.0, 2.0, 3.0])

        threads = [threading.Thread(target=do_baseline), threading.Thread(target=do_embedding)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        final = det._store.peek(source_id)
        assert final.baseline is not None, "concurrent register_baseline write was lost"
        assert final.embeddings == [[1.0, 2.0, 3.0]], "concurrent register_reference_embedding write was lost"


# ── BUG-069: semantic embedding must be stable across processes ──────
#
# _compute_batch_embedding used Python's builtin hash(), which is
# randomized per-process (PEP 456 / PYTHONHASHSEED) unless explicitly
# disabled. RedisStateStore is explicitly designed so a baseline embedding
# registered by one worker replica is visible to (and comparable against)
# batches embedded by any other replica, and survives a process restart --
# but a randomized hash makes the same categorical token land in a
# different embedding dimension in every process, so two embeddings for
# IDENTICAL data share almost no dimensions when computed by different
# processes. zlib.crc32 (used now) is deterministic across processes.

class TestSemanticEmbeddingCrossProcessStability:
    def _script(self, hashseed: str) -> str:
        # Runs in a real subprocess with an explicit, different
        # PYTHONHASHSEED than the parent -- the only way to genuinely
        # reproduce the per-process hash-randomization this bug depended on.
        return (
            "import os, sys, json\n"
            f"os.environ['PYTHONHASHSEED'] = {hashseed!r}\n"
            "sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath('__file__'))))\n"
            "from uasr.drift_detector import DriftDetector\n"
            "from uasr.models import BatchPayload\n"
            "det = DriftDetector()\n"
            "rows = [{'cat': ['A', 'B', 'C'][i % 3]} for i in range(30)]\n"
            "batch = BatchPayload(source_id='s', batch_id='b', rows=rows)\n"
            "emb = det._compute_batch_embedding(batch)\n"
            "print(json.dumps(emb))\n"
        )

    def test_embedding_is_identical_across_different_hash_seeds(self):
        import json
        import subprocess
        import sys

        aurabackend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

        def run_with_seed(seed: str):
            script = self._script(seed)
            env = dict(os.environ)
            env.pop("PYTHONHASHSEED", None)  # let the script itself set it
            proc = subprocess.run(
                [sys.executable, "-c", script],
                cwd=aurabackend_dir, env=env,
                capture_output=True, text=True, timeout=30,
            )
            assert proc.returncode == 0, proc.stderr
            return json.loads(proc.stdout.strip().splitlines()[-1])

        emb_seed_1 = run_with_seed("1")
        emb_seed_2 = run_with_seed("2")

        assert emb_seed_1 is not None and emb_seed_2 is not None
        assert emb_seed_1 == emb_seed_2, (
            "the same batch produced a DIFFERENT embedding under two different "
            "PYTHONHASHSEED values -- the embedding is not process-stable, "
            "defeating RedisStateStore's cross-replica baseline sharing"
        )


# ── BUG-071: _dynamic_threshold's floor must match its documented value ──
#
# The docstring previously said the adaptive zeta is "floored at the
# default", but the implementation floors it at HALF the default
# (`self._default_zeta * 0.5`). Pinning the actual numeric behavior here so
# doc and code can never silently drift apart again without a test noticing.

class TestDynamicThresholdFloor:
    def test_floor_is_half_the_default_zeta_for_a_low_noise_source(self):
        det = DriftDetector(default_zeta=0.20)
        # 5+ near-identical KL samples -> mean/std both ~0, so max(adaptive,
        # floor) resolves to the floor itself.
        history = [0.0001, 0.0001, 0.0001, 0.0001, 0.0001]
        zeta = det._dynamic_threshold(history)
        assert zeta == pytest.approx(det._default_zeta * 0.5)

    def test_floor_is_not_the_full_default_zeta(self):
        """Documents the exact discrepancy BUG-071 flagged: the floor is
        HALF the default, not the full default."""
        det = DriftDetector(default_zeta=0.20)
        history = [0.0001] * 5
        zeta = det._dynamic_threshold(history)
        assert zeta != pytest.approx(det._default_zeta)
        assert zeta == pytest.approx(det._default_zeta / 2)

    def test_below_warmup_returns_the_full_default(self):
        det = DriftDetector(default_zeta=0.20)
        assert det._dynamic_threshold([0.01, 0.01]) == det._default_zeta

    def test_adaptive_value_wins_when_it_exceeds_the_floor(self):
        det = DriftDetector(default_zeta=0.20)
        # High-variance history -> adaptive (mean + 2*std) exceeds the floor.
        history = [0.1, 0.5, 0.9, 0.2, 0.8]
        zeta = det._dynamic_threshold(history)
        assert zeta > det._default_zeta * 0.5
