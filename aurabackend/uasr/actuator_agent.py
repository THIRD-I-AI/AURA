"""
UASR Synthesis Actuator Agent
================================
Generates JIT (Just-In-Time) "shim" scripts to bridge data drift.

Given a DiagnosisResult, the Actuator:
  1. Selects a shim template based on the diagnosis
  2. Uses LLM (with rule-based fallback) to generate a Python transformation script
  3. Returns the shim code for sandbox validation
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import sys
import textwrap
from collections import Counter
from decimal import Decimal
from typing import Any, Collection, Dict, List, Optional, Tuple, cast

import numpy as np

from agents.base import AgentContext, AgentResult, AgentStatus, BaseAgent, Severity
from agents.params import ActuatorAgentParams
from uasr.drift_detector import _NO_DISTRIBUTION, DriftDetector
from uasr.models import NO_CHANGE, ColumnDistribution, DiagnosisResult, DriftType, ShimResult
from uasr.number_text import carries, written

logger = logging.getLogger("uasr.actuator")


class SynthesisActuatorAgent(BaseAgent):
    """
    Generates Python-based data transformation shims to repair drift.

    Two-tier generation: a template for a common pattern, else a pass-through that logs the
    drift. No model provider is involved: UASR depends on no external AI (``uses_llm``), and
    ``tests/test_uasr_no_external_ai.py`` fails the build if a path to one appears.
    """

    name = "SynthesisActuatorAgent"
    description = "Generates JIT shim scripts to bridge detected data drift."
    uses_llm = False

    async def _run(self, ctx: AgentContext, result: AgentResult) -> AgentResult:
        await self._report("Generating recovery shim…", 10)

        params = cast(ActuatorAgentParams, ctx.metadata or {})
        diagnosis_data = params.get("diagnosis")

        recovery_id = params.get("recovery_id", ctx.run_id)

        if isinstance(diagnosis_data, dict):
            diagnosis = DiagnosisResult(**diagnosis_data)
        elif isinstance(diagnosis_data, DiagnosisResult):
            diagnosis = diagnosis_data
        else:
            result.status = AgentStatus.FAILED
            result.error = "No diagnosis provided in metadata"
            return result

        drift_type = params.get("drift_type", "unknown")
        drift_vector = params.get("drift_vector", {})

        await self._report(f"Drift type: {drift_type}, generating shim…", 30)

        # Try template-based generation first. Record which generator won —
        # S41's risk gate auto-deploys only deterministic "template" shims.
        generation_method = "template"
        shim_code = self._template_shim(drift_type, drift_vector, diagnosis)

        # A severe LOCATION SHIFT dispatches to the outlier-clip template
        # above, but clipping is the wrong repair for it: the whole batch's
        # centroid moved, not just a handful of extreme values, so clipping
        # to baseline_mean +/- 3*std collapses every row onto the clip
        # boundary -- a degenerate spike that makes divergence WORSE, not
        # better (measured live: N(100,10) -> N(250,10) clipped to a spike
        # at 130, pre_kl=44.6108 -> post_kl=122.6068). Auto-rescaling
        # production values to satisfy a divergence metric would hide
        # real-world change from downstream consumers -- detecting and
        # escalating is honest, silently rewriting data is not. Escalate to
        # the S41 human-approval queue instead of deploying the clip shim.
        # Rescale (unit-bug) fixes and mild pass-through monitors already
        # dispatch to a different template and are untouched.
        escalation_reason = None
        if shim_code and "UASR Shim - Outlier Clipping" in shim_code:
            escalation_reason = self._location_shift_reason(drift_vector)
            if escalation_reason:
                generation_method = "escalation"
                shim_code = self._escalation_shim(
                    diagnosis, _no_repair(f"the shift in {_columns(drift_vector['affected_columns'])}"), escalation_reason)
        if shim_code and not escalation_reason:
            # ADR-002 phase 2a: none of these templates is proven on the data. Dropping a
            # new column, casting a failed value to None, defaulting a removed column to
            # None, renaming by list order, clipping, and rescaling by a mean ratio are all
            # guesses. They stay as proposals in the approval queue; the only automatic
            # repairs are the per-batch proven rules (prove_* below, RecoveryLoop.prove_repairs).
            escalation_reason = (
                f"ADR-002: the {_template_name(shim_code)} template is not a proven repair; "
                "it is proposed for review and never applied automatically"
            )

        if not shim_code:
            generation_method = "fallback"
            shim_code = self._fallback_shim(drift_type, diagnosis)

        await self._report("Shim generated successfully", 90)

        shim_result = ShimResult(
            recovery_id=recovery_id,
            shim_code=shim_code,
            language="python",
            generation_method=generation_method,
            requires_human_review=bool(escalation_reason),
            escalation_reason=escalation_reason,
        )

        result.output = {
            "shim": shim_result.model_dump(),
            "drift_type": drift_type,
            "diagnosis_summary": diagnosis.root_cause,
        }
        result.artifacts["shim"] = shim_result
        result.artifacts["shim_code"] = shim_code

        result.add_step(
            action="generate_shim",
            tool_name="template_engine",
            input_summary=f"drift_type={drift_type}, action={diagnosis.suggested_action[:100]}",
            output_summary=f"Generated {len(shim_code)} char Python shim",
            severity=Severity.INFO,
        )

        return result

    # ────────────────────────────────────────────────────────────────
    # Template-based shim generation
    # ────────────────────────────────────────────────────────────────

    def _template_shim(
        self,
        drift_type: str,
        drift_vector: Dict[str, Any],
        diagnosis: DiagnosisResult,
    ) -> Optional[str]:
        """Generate a shim from pre-built templates for common drift patterns."""

        if drift_type == DriftType.SCHEMA.value or drift_type == "schema":
            return self._schema_shim(drift_vector, diagnosis)
        elif drift_type == DriftType.STATISTICAL.value or drift_type == "statistical":
            return self._statistical_shim(drift_vector, diagnosis)
        elif drift_type == DriftType.SEMANTIC.value or drift_type == "semantic":
            return None  # Semantic shims need LLM
        return None

    def _schema_shim(self, drift_vector: Dict, diagnosis: DiagnosisResult) -> Optional[str]:
        # BUG-073: every column name spliced into generated shim source below
        # uses `{col!r}` (Python's own repr, which correctly escapes quotes/
        # backslashes) rather than manual f'"{col}"' wrapping. Column names
        # come from drift_vector, itself derived from an upstream (possibly
        # external/influenced) source schema -- an unescaped quote character
        # in a column name used to let arbitrary Python statements break out
        # of the generated string literal before the shim ever reached
        # sandbox validation. Same class of bug shared/sql_identifiers.py's
        # quote_identifier exists to prevent for SQL splicing (security.md).
        change_type = drift_vector.get("type", "schema_change")

        if change_type == "type_change":
            old_types = drift_vector.get("old_types", {})
            new_types = drift_vector.get("new_types", {})

            casts = {col: _python_cast(old_t) for col, old_t in old_types.items()
                     if new_types.get(col, old_t) != old_t}
            if not casts:
                return None

            body = "\n".join(
                f'        if {col!r} in row:\n'
                f'            try:\n'
                f'                row[{col!r}] = _to_{to}(row[{col!r}])\n'
                f'            except (ValueError, TypeError):\n'
                f'                row[{col!r}] = None'
                for col, to in casts.items()
            )
            effect = "Turns " + _and_list([f"'{col}' into {_CAST_WORDS[to]}" for col, to in sorted(casts.items())]) + (
                ". A value that cannot be converted without loss becomes empty.")
            if "str" in casts.values():  # BUG-722
                effect += " A number is written as it arrived: zeros it has lost, as in 1917 for '01917', stay lost."
            return (
                _header("Type Cast Recovery", effect, diagnosis)
                + "\n".join(_CASTS[to] for to in sorted(set(casts.values()))) + '\n\n'
                'def transform(rows: list[dict]) -> list[dict]:\n'
                '    """Apply type-cast recovery to each row."""\n'
                '    result = []\n'
                '    for row in rows:\n'
                f'{body}\n'
                '        result.append(row)\n'
                '    return result\n'
            )

        added = drift_vector.get("added", [])
        removed = drift_vector.get("removed", [])

        if removed and not added:
            default_lines = "\n".join(
                f'        row.setdefault({col!r}, None)'
                for col in removed
            )
            return (
                _header("Missing Column Recovery",
                        f"Adds the missing {_columns(removed)} to every row, empty.", diagnosis)
                + 'def transform(rows: list[dict]) -> list[dict]:\n'
                '    """Restore missing columns with NULL defaults."""\n'
                '    result = []\n'
                '    for row in rows:\n'
                f'{default_lines}\n'
                '        result.append(row)\n'
                '    return result\n'
            )

        if added and not removed:
            keep_cols_str = ", ".join(f'{c!r}' for c in added)
            return (
                _header("Column Filter", f"Removes the new {_columns(added)} from every row.", diagnosis)
                + f'_NEW_COLUMNS = [{keep_cols_str}]\n\n'
                'def transform(rows: list[dict]) -> list[dict]:\n'
                '    """Remove newly added columns not in the expected schema."""\n'
                '    result = []\n'
                '    for row in rows:\n'
                '        filtered = {k: v for k, v in row.items() if k not in _NEW_COLUMNS}\n'
                '        result.append(filtered)\n'
                '    return result\n'
            )

        if added and removed and len(added) + len(removed) > 2:
            # BUG-655: the names do not say which belongs to which. The two lists were paired by
            # position, and they come from sets, so the pairs changed from one start to the next.
            return self._escalation_shim(
                diagnosis, _no_repair(f"the missing {_columns(removed)}: the new {_columns(added)} may stand in for them, "
                                      "but the values do not prove which for which"),
                "columns were replaced and cannot be paired for sure")

        if added and removed:
            return (
                _header("Column Rename Mapping",
                        f"Renames '{added[0]}' to '{removed[0]}'. The values do not prove that they are the same column.",
                        diagnosis)
                + f'_RENAME_MAP = {{{added[0]!r}: {removed[0]!r}}}\n\n'
                'def transform(rows: list[dict]) -> list[dict]:\n'
                '    """Rename new column names back to expected names."""\n'
                '    result = []\n'
                '    for row in rows:\n'
                '        mapped = {}\n'
                '        for k, v in row.items():\n'
                '            new_key = _RENAME_MAP.get(k, k)\n'
                '            mapped[new_key] = v\n'
                '        result.append(mapped)\n'
                '    return result\n'
            )

        return None

    def _statistical_shim(self, drift_vector: Dict, diagnosis: DiagnosisResult) -> Optional[str]:
        affected = drift_vector.get("affected_columns", [])
        max_kl = drift_vector.get("max_kl", 0)
        zeta = drift_vector.get("threshold_zeta", 0.15)

        if not affected:
            return None

        # --- Deterministic rescale (unit-bug) heal --------------------------
        # If a column's batch mean is a near-integer multiple (or divisor) of
        # its baseline mean, the drift is a systematic unit-scale error
        # (e.g. cents mislabelled as dollars, x100). A divide-by-factor shim
        # heals it exactly -- this is value-level healing, no LLM needed.
        col_stats = drift_vector.get("col_stats", {})
        rescale_ops = {}
        for col in affected:
            cs = col_stats.get(col) or {}
            bmean = cs.get("baseline_mean")
            xmean = cs.get("batch_mean")
            if not bmean or not xmean or bmean == 0:
                continue
            ratio = xmean / bmean
            factor = None
            # Candidate scale factors: common unit bugs (10, 100, 1000, 60, ...).
            for cand in (10.0, 100.0, 1000.0, 1e6, 60.0, 3600.0, 24.0, 12.0, 2.0):
                if abs(ratio - cand) / cand < 0.05:       # batch inflated x cand
                    factor = cand
                    break
                if abs(ratio - 1.0 / cand) * cand < 0.05:  # batch deflated / cand
                    factor = 1.0 / cand
                    break
            if factor is not None:
                rescale_ops[col] = factor

        if rescale_ops:
            div_lines = "\n".join(
                f'        if {col!r} in row and isinstance(row[{col!r}], (int, float)):\n'
                f'            row[{col!r}] = row[{col!r}] / {factor!r}'
                for col, factor in rescale_ops.items()
            )
            steps = _and_list([f"divides '{c}' by {f:g}" if f >= 1 else f"multiplies '{c}' by {1 / f:g}"
                               for c, f in sorted(rescale_ops.items())])
            return (
                _header("Unit Rescale (value-level heal)",
                        steps[0].upper() + steps[1:] + ". The factor is a guess from the average of one batch: "
                        "check it with whoever sends the data.", diagnosis)
                + 'def transform(rows: list[dict]) -> list[dict]:\n'
                '    """Divide mis-scaled columns back to baseline units."""\n'
                '    result = []\n'
                '    for row in rows:\n'
                f'{div_lines}\n'
                '        result.append(row)\n'
                '    return result\n'
            )

        bounds: Dict[str, tuple] = {}
        if max_kl > zeta * 5:
            # Severe - clip each drifted column to its own baseline mean +/-
            # 3*std. Per-column (not one global pair) so a column with a
            # tight baseline isn't clipped to a wide neighbour's range.
            # A missing/zero baseline_std means we can't derive a safe band
            # for that column, so it is left alone.
            for col in affected:
                cs = col_stats.get(col) or {}
                bmean = cs.get("baseline_mean")
                bstd = cs.get("baseline_std")
                if bmean is not None and bstd:
                    bounds[col] = (bmean - 3 * bstd, bmean + 3 * bstd)

        if bounds:
            clip_lines = "\n".join(
                f'        if {col!r} in row and isinstance(row[{col!r}], (int, float)):\n'
                f'            _lo, _hi = _CLIP_BOUNDS[{col!r}]\n'
                f'            row[{col!r}] = max(min(row[{col!r}], _hi), _lo)'
                for col in bounds
            )
            bounds_repr = ", ".join(f'{c!r}: ({lo!r}, {hi!r})' for c, (lo, hi) in bounds.items())
            return (
                _header("Outlier Clipping",
                        "Cuts off extreme values: " + _and_list([
                            f"'{c}' never goes below {lo:.6g} or above {hi:.6g}" for c, (lo, hi) in sorted(bounds.items())])
                        + ". A value outside becomes the limit.", diagnosis)
                + f'_CLIP_BOUNDS = {{{bounds_repr}}}\n\n'
                'def transform(rows: list[dict]) -> list[dict]:\n'
                '    """Clip outlier values to each column\'s baseline range."""\n'
                '    result = []\n'
                '    for row in rows:\n'
                f'{clip_lines}\n'
                '        result.append(row)\n'
                '    return result\n'
            )
        elif drift_vector.get("detector") == "wasserstein_martingale":
            # A martingale alarm fired but neither the rescale heal above nor
            # the severe-clip branch found a fix (no col_stats-derived rescale
            # factor, and max_kl is always 0 for this detector so there are no
            # bounds to clip to either). A no-op pass-through shim
            # here would auto-deploy as "fixed" while the real drift the
            # martingale caught goes untouched (see BUG-033) -- return None so
            # _run falls through to LLM generation instead of committing a
            # vacuous template.
            return None
        else:
            # Mild, or no column with a spread to clip to - just log and pass through
            cols_str = ", ".join(f'{c!r}' for c in affected)
            return (
                _header("Drift Monitor (pass-through)", _no_repair(f"the shift in {_columns(affected)}"), diagnosis)
                + '_logger = logging.getLogger("uasr.shim.monitor")\n'
                f'_DRIFT_COLUMNS = [{cols_str}]\n\n'
                'def transform(rows: list[dict]) -> list[dict]:\n'
                '    """Log drift metrics and pass data through unchanged."""\n'
                '    _logger.warning(\n'
                f'        "Statistical drift in columns: %s (KL={max_kl:.4f}, zeta={zeta:.4f})",\n'
                '        _DRIFT_COLUMNS,\n'
                '    )\n'
                '    return rows\n'
            )

    @staticmethod
    def _location_shift_reason(drift_vector: Dict[str, Any]) -> Optional[str]:
        """Detect a location shift: the batch's own mean sits many
        baseline-sigmas from the baseline mean, meaning the whole
        distribution moved rather than a few extreme values contaminating
        an otherwise-centered batch. Uses the same +/-3*std band the clip
        shim would use as bounds -- if the batch centroid itself falls
        outside that band, clipping has nothing sensible left to preserve.
        """
        affected = drift_vector.get("affected_columns", [])
        col_stats = drift_vector.get("col_stats", {})
        for col in affected:
            cs = col_stats.get(col) or {}
            bmean = cs.get("baseline_mean")
            bstd = cs.get("baseline_std")
            xmean = cs.get("batch_mean")
            if bmean is None or not bstd or xmean is None:
                continue
            shift_sigmas = abs(xmean - bmean) / bstd
            if shift_sigmas > 3:
                return (
                    f"column '{col}': batch mean {xmean:.4f} is {shift_sigmas:.1f} "
                    f"baseline-sigmas from the baseline mean {bmean:.4f} "
                    f"(baseline_std={bstd:.4f}) -- a location shift, not outlier "
                    "contamination."
                )
        return None

    def _escalation_shim(self, diagnosis: DiagnosisResult, effect: str, reason: str) -> str:
        """No-op audit shim for drift routed to human approval (see _run).

        Does not transform data, so there is nothing to approve: a human reads `effect`
        and `reason` and dismisses it via POST /uasr/recovery/{id}/reject.
        """
        return (
            '"""UASR Shim - Escalated (no auto-transform)\n'
            f'Effect: {_doc_safe(effect)}\n'
            f'Reason: {_doc_safe(reason)}\n'
            f'Generated for drift: {_doc_safe(diagnosis.root_cause)}\n'
            'Held for a person -- see GET /uasr/recovery/pending.\n'
            '"""\n\n'
            '_logger = logging.getLogger("uasr.shim.escalated")\n\n'
            'def transform(rows: list[dict]) -> list[dict]:\n'
            '    """No-op: does not modify data."""\n'
            f'    _logger.warning({reason!r})\n'
            '    return rows\n'
        )

    # ────────────────────────────────────────────────────────────────
    # LLM-assisted shim generation
    # ────────────────────────────────────────────────────────────────

    # ────────────────────────────────────────────────────────────────
    # Fallback shim
    # ────────────────────────────────────────────────────────────────

    def _fallback_shim(self, drift_type: str, diagnosis: DiagnosisResult) -> str:
        """Last-resort: generate a pass-through shim that logs the issue."""
        return textwrap.dedent(f'''\
            """UASR Shim — Fallback (pass-through with logging)
            Effect: {_no_repair("this kind of change")}
            Could not generate a specific fix for: {_doc_safe(diagnosis.root_cause)}
            Manual intervention may be required.
            """

            import logging
            _logger = logging.getLogger("uasr.shim.fallback")

            def transform(rows: list[dict]) -> list[dict]:
                """Pass data through and log the unresolved drift."""
                _logger.warning(
                    "UASR fallback shim active — drift_type=%s, cause=%s",
                    {str(drift_type)!r},
                    {diagnosis.root_cause[:200]!r},
                )
                return rows
        ''')


# ────────────────────────────────────────────────────────────────────
# Helpers
# ────────────────────────────────────────────────────────────────────

def _doc_safe(text: Any) -> str:
    """Make untrusted text safe to place inside a generated shim's docstring.

    BUG-265 (residual of BUG-073): column names and the LLM-supplied root cause were
    spliced raw between the triple quotes of the generated module docstring, so a
    value containing three double quotes closed the docstring and the rest of it
    became shim code. Quotes and backslashes are replaced and the text is put on one
    line; anywhere the value is used as DATA it is emitted with ``!r`` instead."""
    return " ".join(str(text).replace("\\", "/").replace('"', "'").split())


def _header(title: str, effect: str, diagnosis: DiagnosisResult) -> str:
    """The shim's docstring, with the line that ``models.shim_effect`` reads back."""
    return (
        f'"""UASR Shim - {title}\n'
        f'Effect: {_doc_safe(effect)}\n'
        f'Generated for drift: {_doc_safe(diagnosis.root_cause)}\n'
        '"""\n\n'
    )


def _no_repair(what: str) -> str:
    return f"{NO_CHANGE}: AURA has no repair for {what}. Fix the data at its source, or register it as the new baseline if it is right."


def _and_list(parts: List[str]) -> str:
    return " and ".join(filter(None, (", ".join(parts[:-1]), *parts[-1:])))


def _columns(names: List[str]) -> str:
    return ("column " if len(names) == 1 else "columns ") + _and_list([f"'{n}'" for n in sorted(names)])


def _template_name(shim_code: str) -> str:
    first = shim_code.split("\n", 1)[0]
    return first.replace('"""UASR Shim - ', "").replace('"""UASR Shim — ', "").strip() or "generated"


# BUG-654: the plain constructors lose data in silence: bool("false") is True, int(6.7) is 6, str(None) is "None".
_CASTS = {
    "bool": '''def _to_bool(value):
    known = {"true": True, "1": True, "false": False, "0": False}
    text = str(value).strip().lower()
    if text not in known:
        raise ValueError(value)
    return known[text]
''',
    "float": '''def _to_float(value):
    number = float(value)
    if not abs(number) < float("inf"):
        raise ValueError(value)
    return number
''',
    "int": '''def _to_int(value):
    if isinstance(value, bool):
        return int(value)
    whole, _, fraction = str(value).strip().partition(".")
    if fraction.strip("0") or (isinstance(value, float) and abs(value) >= 2 ** 53):  # a larger float is rounded
        raise ValueError(value)
    return int(whole)
''',
    "str": '''def _to_str(value):
    return None if value is None else str(value)
''',
}
_CAST_WORDS = {"bool": "true or false", "float": "a number", "int": "a whole number", "str": "text"}


def _python_cast(dtype: str) -> str:
    """Map a dtype string to a Python type constructor name."""
    dtype_lower = dtype.lower()
    if "int" in dtype_lower:
        return "int"
    if "float" in dtype_lower or "double" in dtype_lower or "numeric" in dtype_lower or "decimal" in dtype_lower:
        return "float"
    if "bool" in dtype_lower:
        return "bool"
    return "str"


# ────────────────────────────────────────────────────────────────────
# Proven repairs (ADR-002, "What proven means for each repair")
# --------------------------------------------------------------------
# Pure functions over one batch and the source's baseline profile. Each either
# returns a repair with the evidence that its rule was met, or says why it cannot
# be proven -- it never picks the likeliest answer. The caller
# (RecoveryLoop.prove_repairs) quarantines whatever is not proven.
# ────────────────────────────────────────────────────────────────────

_RENAME_MATCH = 0.99            # ADR-002: >= 99% of values fit the baseline column
_RENAME_CLOSE = 0.90            # a second candidate this good makes a match ambiguous
_MIN_FINGERPRINT_VALUES = 20    # fewer values cannot tell two columns apart
_SCALE_INSIDE = 0.999           # ADR-002: >= 99.9% of values back inside the baseline range
_SCALE_POWERS = tuple(n for n in range(-9, 10) if n != 0)
_SCALE_NEIGHBOURS = (0.5, 0.8, 1.25, 2.0)  # factors a proven power of ten must beat
_RATE_MEAN_Z = 3.0  # BUG-622: standard errors the mean of a batch a rate explains too may be from the baseline's
# The baseline's range is the min/max of a finite sample, so clean values land past it
# (about 2n/(n0+1) of n values -- more than 0.1% for any batch of real size): widen it
# by half its span on each side. A wrong power of ten still lands far outside, and the
# moments, histogram and neighbour checks carry the discrimination.
_RANGE_MARGIN = 0.5

_INT_TYPES = {"int", "integer", "int8", "int16", "int32", "int64", "bigint", "smallint", "tinyint", "long"}
_FLOAT_TYPES = {"float", "double", "float32", "float64", "real", "double precision"}
_BOOL_TYPES = {"bool", "boolean"}
_STR_TYPES = {"str", "string", "text", "varchar", "char", "object"}
# As many digits as a float can hold, because the checks compare the numbers as floats (BUG-731).
_INT_LITERAL = re.compile(r"[+-]?\d{1,308}")
_DECIMAL_LITERAL = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")


def _is_number(v: Any) -> bool:
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return True
    return isinstance(v, float) and math.isfinite(v)


def _normalised_name(name: str) -> str:
    return "".join(ch for ch in str(name).lower() if ch.isalnum())


def _baseline_range(dist: ColumnDistribution) -> Optional[Tuple[float, float]]:
    edges = DriftDetector._baseline_edges(dist.histogram or {})
    if edges is None or dist.mean is None:
        return None
    lo, hi = edges[0], edges[-1]
    margin = _RANGE_MARGIN * (hi - lo) or 1e-9 * max(1.0, abs(lo))
    return lo - margin, hi + margin


def _moments_match(values: List[float], dist: ColumnDistribution, spread: bool = True) -> bool:
    """Mean and spread agree with the baseline's within five standard errors of the
    two samples, so a correct repair fails this about once in a million batches.
    ``spread=False`` checks the mean only: a sample's standard deviation is unstable
    in a heavy tail, so it is no reliable evidence AGAINST a factor (BUG-622)."""
    n = len(values)
    n0 = max(int(dist.sample_size or 0), 1)
    mu, sigma = float(dist.mean or 0.0), float(dist.std or 0.0)
    arr = np.asarray(values, dtype=float)
    mean = float(arr.mean())
    if sigma <= 1e-12:
        return abs(mean - mu) <= 1e-9 * max(1.0, abs(mu))
    if abs(mean - mu) > 5 * sigma * math.sqrt(1 / n + 1 / n0):
        return False
    if n < 2 or not spread:
        return True
    ratio = float(arr.std()) / sigma
    t = 5 * math.sqrt(1 / (2 * n) + 1 / (2 * n0)) + 0.05
    return 1 / (1 + t) <= ratio <= 1 + t


def location_shift(values: List[Any], dist: Optional[ColumnDistribution]) -> Optional[Tuple[float, float]]:
    """(z, P(new > baseline)) when the values sit significantly and materially above or
    below the numeric baseline, else None.

    BUG-575: the sandbox's check on every numeric column of the rows to be returned.
    The detector's aligned histogram merges bins to >= 20 rows of the smaller sample,
    so a heavy-tailed column (lognormal, nearly all its mass in the first bins) keeps
    a x2.5 fault inside one merged bin and moves no count; its mean moves under the
    2-sigma location rule. A mean test needs the spread, which a heavy tail's sample
    estimates badly (a clean lognormal batch reached 5.3 standard errors). The
    Mann-Whitney rank-sum test needs neither: on the baseline's own 50 bins (the
    under- and overflow bins at the ends) both samples are exchangeable when nothing
    changed, ties are corrected for, and its null is the standard normal whatever the
    column's shape.

    A unique int column is an identifier, which carries no distribution to compare
    (BUG-573): a sequential key moves past the baseline every batch, so it never
    counts as shifted here.

    The test itself is ``DriftDetector._rank_shift`` (BUG-579 review): detect()
    uses it too, so /uasr/ingest and the MAPE-K worker, which call detect() alone,
    still catch a shift the rows prove.
    """
    if dist is None:
        return None
    # BUG-579 adversarial review: read the values as the detector does, so a numeric
    # string ("112.50") counts as the number it is.
    try:
        arr = np.asarray(values, dtype=float)
    except (TypeError, ValueError):
        return None
    if arr.ndim != 1 or not np.isfinite(arr).all():
        return None
    return DriftDetector._rank_shift(arr.tolist(), dist)


def _mean_z(values: List[float], dist: ColumnDistribution) -> float:
    """How many standard errors of the two samples the batch's mean is from the baseline's."""
    n = len(values)
    n0 = max(int(dist.sample_size or 0), 1)
    mu, sigma = float(dist.mean or 0.0), float(dist.std or 0.0)
    gap = abs(float(np.mean(values)) - mu)
    se = sigma * math.sqrt(1 / n + 1 / n0)
    if se <= 1e-12:
        return 0.0 if gap <= 1e-9 * max(1.0, abs(mu)) else math.inf
    return gap / se


def _fits_baseline(values: List[float], dist: ColumnDistribution, spread: bool = True) -> Tuple[float, bool]:
    """(share inside the baseline's range, whether the values are indistinguishable
    from the baseline: >= 99.9% inside, same moments, and the detector's own
    aligned-histogram G test finds no difference). ``spread=False`` leaves the
    standard deviation out of the moments (``_moments_match``)."""
    bounds = _baseline_range(dist)
    edges = DriftDetector._baseline_edges(dist.histogram or {})
    if bounds is None or edges is None or not values:
        return 0.0, False
    arr = np.asarray(values, dtype=float)
    inside = float(((arr >= bounds[0]) & (arr <= bounds[1])).mean())
    if inside < _SCALE_INSIDE or not _moments_match(values, dist, spread):
        return inside, False
    _, significant = DriftDetector._aligned_kl(
        DriftDetector._histogram_on_edges(arr, edges)["counts"], dist.histogram["counts"])
    return inside, not significant


def prove_cast_values(values: List[Any], dist: Optional[ColumnDistribution]) -> Tuple[bool, str]:
    """Whether values a retype cast back are the column's own values: (proven, why not).

    BUG-577 (real-data lane): a lossless cast proves the representation, not the values. COMPAS
    priors_count x2.5 arrives as floats; the whole-valued ones (an even count x2.5)
    cast back to int exactly, so the batch came back "retyped" with 5 for a true 2.
    ADR-002's accuracy rule outranks the per-row wording of the retype row: the
    cast-back values must also pass the proof every other repair passes -- the
    rescale's (``_fits_baseline``: >= 99.9% inside the range, same moments, the
    detector's aligned-histogram G test) for a numeric column, the detector's label
    G test (``_categorical_significant``) for a categorical one.

    An identifier or date carries no distribution (BUG-573): a sequential key moves
    past the baseline every batch, so its values are not compared; the detector's
    identifier checks still run on the cast rows. A column the baseline holds no
    values of has nothing to compare with: not proven.
    """
    if not values:
        return True, ""
    if dist is None:
        return False, "the baseline holds no values of the column to compare the cast values with"
    if dist.role in _NO_DISTRIBUTION:
        return True, ""
    hist = dist.histogram or {}
    if _baseline_range(dist) is not None:
        try:
            arr = np.asarray(values, dtype=float)
        except (TypeError, ValueError):
            return False, "the cast values are not numeric, but the baseline column is"
        inside, ok = _fits_baseline(arr.tolist(), dist)
        if ok:
            return True, ""
        return False, (
            f"the cast values do not match the baseline's distribution ({inside:.1%} inside its "
            "range, or its mean, spread or histogram differ), so the change is not only a type")
    cats = hist.get("categories")
    if isinstance(cats, dict) and cats:
        counts = Counter(str(v) for v in values)
        if not DriftDetector._categorical_significant(counts, cats):
            return True, ""
        return False, "the cast values' labels differ from the baseline's, so the change is not only a type"
    return False, "the baseline column has no distribution to compare the cast values with"


def fingerprint(values: List[Any], dist: Optional[ColumnDistribution]) -> Tuple[float, bool]:
    """(share of values that fit the baseline column, whether their distribution matches it).

    "Fit" means the same kind -- numeric against a numeric baseline, text against a
    categorical one -- and inside its support: the baseline's range, or its set of
    categories. The distribution test is the detector's own aligned-histogram G test,
    so a column matches only when the drift check itself would call it unchanged.
    """
    if not values or dist is None:
        return 0.0, False
    hist = dist.histogram or {}
    edges = DriftDetector._baseline_edges(hist)
    bounds = _baseline_range(dist)
    if edges is not None and bounds is not None:
        lo, hi = bounds
        nums = [float(v) for v in values if _is_number(v)]
        support = sum(1 for v in nums if lo <= v <= hi) / len(values)
        if len(nums) != len(values):
            return support, False
        _, significant = DriftDetector._aligned_kl(
            DriftDetector._histogram_on_edges(nums, edges)["counts"], hist["counts"])
        return support, not significant and _moments_match(nums, dist)
    cats = hist.get("categories")
    if isinstance(cats, dict) and cats:
        keys = list(cats)
        counts = Counter(str(v) for v in values if not _is_number(v))
        inside = sum(counts.get(k, 0) for k in keys)
        _, significant = DriftDetector._aligned_kl(
            [0, *(counts.get(k, 0) for k in keys), len(values) - inside], [cats[k] for k in keys])
        return inside / len(values), not significant
    return 0.0, False


def prove_renames(
    added: List[str],
    removed: List[str],
    rows: List[Dict[str, Any]],
    baseline: Dict[str, ColumnDistribution],
) -> Tuple[Dict[str, Tuple[str, Dict[str, Any]]], List[str]]:
    """Pair new columns with removed ones, only where ADR-002's rename rule is met.

    New column ``a`` is renamed back to removed column ``r`` when ``a`` matches ``r``
    -- by normalised name, or by value fingerprint (>= 99% of values fit ``r`` and the
    distribution matches) -- and nothing else comes close: ``a`` matches no other
    removed column, no other new column matches ``r``, and no column on either side
    fits >= 90%. Returns ``({new: (old, proof)}, reasons)``, one reason per removed
    column left unpaired. A new column left unpaired is simply a new column.
    """
    values = {a: [r.get(a) for r in rows if r.get(a) is not None] for a in added}
    matches: Dict[str, Dict[str, Dict[str, Any]]] = {a: {} for a in added}
    close: Dict[str, set] = {a: set() for a in added}
    for a in added:
        for r in removed:
            by_name = bool(_normalised_name(a)) and _normalised_name(a) == _normalised_name(r)
            ratio, dist_ok = 0.0, False
            if len(values[a]) >= _MIN_FINGERPRINT_VALUES and r in baseline:
                ratio, dist_ok = fingerprint(values[a], baseline[r])
            if by_name or (ratio >= _RENAME_MATCH and dist_ok):
                matches[a][r] = {
                    "rule": "normalised_name" if by_name else "value_fingerprint",
                    "from": a,
                    "match_ratio": round(ratio, 6),
                    "distribution_match": dist_ok,
                }
            elif ratio >= _RENAME_CLOSE:
                close[a].add(r)

    renames: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    reasons: List[str] = []
    for r in removed:
        claimants = sorted(a for a in added if r in matches[a] or r in close[a])
        if len(claimants) == 1:
            a = claimants[0]
            if r in matches[a] and len(matches[a]) == 1 and not close[a]:
                renames[a] = (r, matches[a][r])
                continue
        if not claimants:
            reasons.append(
                f"column '{r}' is missing from the batch and no new column matches it by name "
                "or by values; restoring it would be a guess")
        else:
            reasons.append(
                f"column '{r}' is missing and its rename is ambiguous (candidates {claimants}); "
                "ADR-002 needs exactly one match with no close second")
    return renames, reasons


def canonical_type(dtype: Any) -> Optional[str]:
    """The cast target for a baseline type name, or None when no lossless cast is defined."""
    d = str(dtype).strip().lower()
    if d in _INT_TYPES:
        return "int"
    if d in _FLOAT_TYPES:
        return "float"
    if d == "number":
        return "number"
    if d in _BOOL_TYPES:
        return "bool"
    if d in _STR_TYPES:
        return "str"
    return None


def _exact_float(s: str) -> Optional[float]:
    if not _DECIMAL_LITERAL.fullmatch(s):
        return None
    x = float(s)
    # repr(x) is the shortest text that round-trips x, so equal decimal values mean
    # the text held no digit the float cannot carry ("0.10000000000000001" fails).
    if not math.isfinite(x) or Decimal(repr(x)) != Decimal(s):
        return None
    return x


def cast_losslessly(value: Any, target: str, written_as: Optional[Collection[str]] = None) -> Tuple[bool, Any]:
    """Cast ``value`` back to ``target`` only if the cast round-trips exactly (ADR-002).

    Returns ``(True, cast_value)`` or ``(False, None)``. None stays None: a missing
    value is the null-rate check's business, not a cast. Text with more than one
    reading ("yes" or "1" for a bool, "007" or "+5" for an int) does not round-trip,
    so it is never cast. Nor is a number with more than one text: ``written_as`` is how the text
    column writes its numbers (BUG-722).
    """
    if value is None:
        return True, None
    if target == "int":
        if _is_number(value) and isinstance(value, int):
            return True, value
        if isinstance(value, float) and math.isfinite(value) and value.is_integer() and carries(value):
            return True, int(value)
        if isinstance(value, str) and _INT_LITERAL.fullmatch(value) and str(int(value)) == value:
            return True, int(value)
        return False, None
    if target in ("float", "number"):
        if isinstance(value, float):
            return (True, value) if math.isfinite(value) else (False, None)
        if _is_number(value):
            if target == "number":
                return True, value
            return (True, float(value)) if int(float(value)) == value else (False, None)
        if isinstance(value, str):
            if target == "number" and _INT_LITERAL.fullmatch(value) and str(int(value)) == value:
                return True, int(value)
            x = _exact_float(value)
            return (True, x) if x is not None else (False, None)
        return False, None
    if target == "bool":
        if isinstance(value, bool):
            return True, value
        if isinstance(value, str) and value in ("true", "false", "True", "False"):
            return True, value.lower() == "true"
        return False, None
    if target == "str":
        if isinstance(value, str):
            return True, value
        text = written(value, written_as or ()) if isinstance(value, bool) or _is_number(value) else None
        return text is not None, text
    return False, None


def restore_scaled(
    value: Any, power: int, kind: Optional[str] = None, decimals: Optional[int] = None,
) -> Optional[float]:
    """The value that, scaled by 10**power, gives exactly ``value`` -- or None.

    Floating-point scaling is not exactly reversible (0.07 * 100 is 7.000000000000001),
    so the plain quotient can miss the original by an ulp. The shortest decimal near
    the quotient is tried first, and a candidate is accepted only if re-applying the
    fault reproduces ``value`` bit for bit.

    ``kind`` is the baseline column's value kind. BUG-575: the restored value must be
    of that kind, because the destination's truth is. An int column scaled up by 10
    holds multiples of 10; 407 is not one, and restoring it as 40.7 put a float in an
    int column (a x11 fault "explained" as x10). Such a value is not exactly 10**power
    times any value of the column, so it has no restoration: None. A float column's
    value restores as a float even when it arrived as a JSON int (500 -> 50.0).

    ``decimals`` is the most decimal places any baseline value of the column has
    (``ColumnDistribution.decimals``). BUG-575: a value the column records to one
    decimal (170.3) that a x1050 fault sent as 178815.0 "restores" by x1000 to 178.815,
    exactly, and a 5% factor hides inside a wide column's spread; but no value of that
    column has three decimals, so it is not 10**power times any of its values: None.
    A correct restoration is the truth, recorded to the column's own precision.

    BUG-577: scaling a float is many-to-one -- 5.247 and the next float up,
    5.247000000000001, both become 524.7 at x100. A column recorded to a fixed
    precision admits only one of them; a float column that carries full float
    digits (``kind`` "float", ``decimals`` None) admits both, so the original is
    unknown and picking the shorter is a guess (a real dataset held the longer
    one): None. With no kind given nothing is known of the column, as before.

    BUG-622: a column recorded to a fixed precision is also scaled in decimals, not only
    in binary floats: an amount in integer cents is exactly 100 times its dollars, yet
    35.7 * 100 is 3570.0000000000005, so the float check above refused a tenth to a third of
    the cent values of a two-decimal column and one refusal voids the column. With the
    precision known (``decimals``), a value that scales back exactly in decimal
    arithmetic (``_restore_scaled_decimal``) is restored too. Such values may carry no
    evidence of the factor, and a batch of them is held to a stricter scale proof
    (``prove_scale``, ``_rate_not_excluded``).
    """
    restored = _restore_scaled(value, power)
    if restored is None and decimals is not None:
        restored = _restore_scaled_decimal(value, power)
    if restored is None:
        return None
    if decimals is not None and DriftDetector._decimal_places(restored) > decimals:
        return None
    if decimals is None and kind == "float" and _has_other_preimage(value, power, float(restored)):
        return None
    if kind not in ("int", "float"):
        return restored
    if kind == "float":
        return float(restored)
    if isinstance(restored, int):
        return restored
    if not restored.is_integer():
        return None
    # Accepted only if the integer itself reproduces the value sent, bit for bit.
    whole = int(restored)
    factor = 10 ** abs(power)
    forward = (whole * factor,) if power > 0 else (whole / factor, whole * 10.0 ** power)
    return whole if value in forward else None


def _has_other_preimage(value: Any, power: int, restored: float) -> bool:
    """A float next to ``restored`` that the same fault also turns into ``value``.

    Scaling is monotone, so the floats that scale to one value are a contiguous run:
    if neither neighbour is in it, ``restored`` is the only one."""
    factor = 10 ** abs(power)
    for cand in (math.nextafter(restored, -math.inf), math.nextafter(restored, math.inf)):
        forward = (cand * factor,) if power > 0 else (cand / factor, cand * 10.0 ** power)
        if value in forward:
            return True
    return False


def _restore_scaled(value: Any, power: int) -> Optional[float]:
    factor = 10 ** abs(power)
    if isinstance(value, int):
        if power < 0:
            return value * factor
        q, rem = divmod(value, factor)
        if rem == 0:
            return q
    approx = value / factor if power > 0 else value * factor
    for cand in (float(f"{approx:.15g}"), approx):
        forward = (cand * factor,) if power > 0 else (cand / factor, cand * 10.0 ** power)
        if value in forward:
            return cand
    return None


def _restore_scaled_decimal(value: Any, power: int) -> Optional[float]:
    """``value`` divided by 10**power in decimal arithmetic, as the float it writes as, or None.

    Accepted only when that float's shortest decimal scaled back by 10**power is exactly
    the value sent, so a value the float can not hold (a quotient of more than 15
    significant digits) has no restoration here."""
    if not _is_number(value):
        return None
    sent = Decimal(repr(value))
    restored = float(sent.scaleb(-power))
    return restored if Decimal(repr(restored)).scaleb(power) == sent else None


def in_baseline_range(value: float, dist: ColumnDistribution) -> bool:
    bounds = _baseline_range(dist)
    return bounds is not None and bounds[0] <= value <= bounds[1]


def reads_better_as_sent(sent: float, restored: float, dist: ColumnDistribution) -> bool:
    """Whether a value of a rescaled column may still be in the old unit (BUG-659): as sent it lies in the range the
    baseline itself spans (``_baseline_range`` without its margin for values not seen yet), restored it does not, and as
    sent it is the nearer of the two in size to what the column usually holds. A column that starts at 0 spans every
    value sent in a much larger unit, so the range alone does not say that one is ordinary."""
    edges = DriftDetector._baseline_edges(dist.histogram)
    usual = math.hypot(dist.mean, dist.std)
    return (edges[0] <= sent <= edges[-1] and not edges[0] <= restored <= edges[-1]
            and abs(math.log(abs(sent) / usual)) <= abs(math.log(abs(restored) / usual)))


# At least this many values must carry digits that only the multiplication leaves. Converted by a rate and rounded, the
# same values are ones that the multiplication does not explain: if half the batch had been, ten with the digits and
# none without an explanation would have a chance of 1 in 1,000 (0.5 ** 10).
_DIGIT_TRACES = 10


def _rate_not_excluded(values: List[Any], power: int, dist: ColumnDistribution) -> bool:
    """Whether a conversion by a rate near 10**power, rounded as amounts are, could have given this batch too: then "every
    value restores exactly" proves nothing about the factor, and a person has to say which it was.

    Only the digits a float multiplication leaves exclude a rate: the true factor alone restores 1998.9999999999998. They
    speak for the batch if multiplying explains every value (35.7 * 100 is 3570.0000000000005, so a 3570 was not made that
    way) and if enough rows carry them, because one says nothing about the rows beside it.

    Everything else leaves no trace of the factor. Integer cents of a two-decimal amount (BUG-622): every whole number
    restores to a valid amount. Trailing zeros (BUG-635, BUG-658, BUG-664): $126 at 104 yen is 13,104, which is written
    13,100, and that divides by 100 to a whole $131. A column that carries a float's full digits (BUG-661): every value
    restores.
    """
    if dist.decimals is None:
        return True
    allowed = dist.decimals - power
    # a whole float (8555.0) has no places; _decimal_places counts its ".0"
    traces = sum(not float(v).is_integer() and DriftDetector._decimal_places(v) > allowed for v in values)
    return traces < _DIGIT_TRACES or any(_restore_scaled(v, power) is None for v in values)


def digits_lost(restored: Collection[Any], dist: ColumnDistribution) -> bool:
    """Whether the column's values carry more digits than these do (BUG-660): thousandths of a degree as integers (36841)
    restore to 36.841, and the column holds 36.84129731003271. Whatever the factor, what was measured is not in the
    batch. Where only some of the column's values are that long, a few rows without one are no sign of it."""
    return ((1 - (dist.full_digits or 0.0)) ** len(restored) < 0.001
            and DriftDetector._recorded_decimals(np.unique([float(v) for v in restored])) is not None)


def prove_scale(
    values: List[Any], dist: Optional[ColumnDistribution], approved: Collection[str] = (), lapsed: Collection[str] = (),
) -> Tuple[Optional[int], Dict[str, Any]]:
    """Find the one power of ten that explains a drifted numeric column (ADR-002).

    Returns ``(power, proof)`` when exactly one factor 10**n (n = -9..9, n != 0) brings
    >= 99.9% of the values inside the baseline's range with the baseline's mean,
    spread and histogram; the unscaled values do not fit; and no factor near it
    (``_SCALE_NEIGHBOURS``) fits either. Otherwise ``(None, {"reason": ...})``.

    ``approved`` holds the factors (as ``repr(float)``, the signature's param) a person approved for this
    column (ADR-002 phase 2c). A batch that a rate near the factor explains too (``_rate_not_excluded``) is held to a
    mean test that guesses which of the two it was (``_RATE_MEAN_Z``); a person has answered that, so the test is
    waived for an approved factor and the ordinary proof still decides. The proof then says ``approved``.
    ``lapsed`` holds the factors whose approval ended with nobody having decided since. The test is waived for them
    too, but the proof does not say ``approved``: the repair is proposed, so that a person is asked again instead of
    the batch being held in silence.
    """
    if dist is None or _baseline_range(dist) is None:
        return None, {"reason": "the baseline column is not numeric, so no unit factor applies"}
    if not values or not all(_is_number(v) for v in values):
        return None, {"reason": "the column holds non-numeric values, so no unit factor applies"}
    nums = np.asarray([float(v) for v in values], dtype=float)

    def fit(factor: float, spread: bool = True) -> Tuple[float, bool]:
        return _fits_baseline(list(nums / factor), dist, spread)

    if fit(1.0)[1]:
        return None, {"reason": "the values already fit the baseline unscaled, so the drift is not a unit error"}
    results = {n: fit(10.0 ** n) for n in _SCALE_POWERS}
    passing = [n for n, (_, ok) in results.items() if ok]
    if len(passing) != 1:
        return None, {"reason": (
            "no power of ten brings the values back inside the baseline" if not passing
            else f"more than one factor fits ({[10.0 ** n for n in passing]}), so the scale is ambiguous"
        )}
    n = passing[0]
    # BUG-622: when the digits say nothing about the factor (USD dollars to EUR cents at 0.8 are 80 times the
    # dollars, and whole numbers like the USD cents), the batch's distribution alone must pin it, and it must do so
    # beyond the noise of one sample: a neighbouring factor the mean and the histogram still accept is
    # not ruled out by a standard deviation that happens to differ (a heavy tail's does, often), and the
    # chosen factor must hold the mean tightly: a true unit change is within 3 standard errors 99.7% of the time.
    rate_not_excluded = _rate_not_excluded(values, n, dist)
    # "No other factor does": a batch that also fits at 0.8x or 1.25x the factor does
    # not pin the factor down -- a x7 or x12 fault would pass as x10 (ADR-002).
    near = [m for m in _SCALE_NEIGHBOURS if fit(10.0 ** n * m, spread=not rate_not_excluded)[1]]
    if near:
        return None, {"reason": (
            f"factor {10.0 ** n:g} fits, but so do {[10.0 ** n * m for m in near]}; "
            "the values do not pin the scale down")}
    param = repr(10.0 ** n)
    z = _mean_z(list(nums / 10.0 ** n), dist) if rate_not_excluded else 0.0
    if z > _RATE_MEAN_Z and param not in approved and param not in lapsed:
        return None, {"reason": (
            f"factor {10.0 ** n:g} fits only loosely (the batch's mean is {z:.1f} standard errors from the "
            "baseline's), and a conversion rate near it would give values like these too; "
            "the values do not pin the scale down")}
    return n, {
        "rule": "unit_scale",
        "factor": 10.0 ** n,
        "inside_ratio": round(results[n][0], 6),
        "runner_up_inside_ratio": round(max(r for m, (r, _) in results.items() if m != n), 6),
        "neighbours_rejected": [10.0 ** n * m for m in _SCALE_NEIGHBOURS],
        "baseline": dist.identity(),  # what the batch was measured against, and what an approval of it is given for
        # The mean test an approval waives is not forgotten: how far this batch's mean sits from the baseline's is
        # on the proof, so a drift after the approval (a conversion rate near the factor replacing the unit change)
        # is a number somebody can watch, and ``_prove_repairs`` raises it as a warning past the test's own limit.
        **({"rate_not_excluded": True, "mean_z": round(z, 2)} if rate_not_excluded else {}),
        **({"approved": True} if rate_not_excluded and param in approved else {}),
    }
