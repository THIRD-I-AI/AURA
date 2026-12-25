"""
UASR Diagnostic Reflector Agent
=================================
Specialized agent that analyzes drift events and error logs to
hypothesize root causes. Part of the Controller-Reflector-Actuator loop.

Given a drift vector D⃗ and associated metadata, the Reflector:
  1. Classifies the drift category (schema, statistical, semantic)
  2. Analyzes affected columns and severity
  3. Produces a structured diagnosis with root-cause hypothesis
  4. Suggests a concrete recovery action for the Actuator
"""
from __future__ import annotations

import logging
import os
import sys
from typing import Any, Dict, Optional, cast

from agents.base import AgentContext, AgentResult, AgentStatus, BaseAgent, Severity
from agents.params import ReflectorAgentParams
from uasr.actuator_agent import _and_list, _columns
from uasr.models import DiagnosisResult, DriftDetectionResult, DriftType

logger = logging.getLogger("uasr.reflector")


def _what_changed(drift: DriftDetectionResult) -> str:
    """What is different about the batch, for the person who decides on a repair of it (BUG-644)."""
    dv = drift.drift_vector
    kind = dv.get("type")
    columns = _columns(drift.affected_columns)
    if kind == "schema_change":
        gone, new = dv.get("removed"), dv.get("added")
        return " ".join(([f"The data no longer has the {_columns(gone)}."] if gone else [])
                        + ([f"The data has the new {_columns(new)}."] if new else []))
    if kind == "type_change":
        return "The type of the values changed: " + _and_list(
            [f"'{c}' from {dv['old_types'][c]} to {dv['new_types'][c]}" for c in sorted(dv["old_types"])]) + "."
    if kind == "format_change":
        return f"The values of {columns} are written in another format than in the baseline."
    if kind == "lost_digits":
        return f"The values of {columns} have fewer digits than in the baseline. {drift.details}"
    if drift.drift_type == DriftType.STATISTICAL and "max_kl" in dv:
        return (f"The values of {columns} are spread differently than in the baseline "
                f"(shift score {dv['max_kl']:.2f}, limit {dv.get('threshold_zeta', 0.15):.2f}).")
    if drift.drift_type == DriftType.STATISTICAL:
        return f"The values of {columns} as a whole have moved away from the baseline."
    if drift.drift_type == DriftType.SEMANTIC:
        return f"The batch as a whole no longer resembles the baseline (distance {drift.cosine_distance or 0.0:.2f})."
    return drift.details or "AURA could not tell what changed."


class DiagnosticReflectorAgent(BaseAgent):
    """
    Analyzes a drift event and produces a structured diagnosis.

    Rule-based only: no model provider is involved. UASR depends on no external AI
    (``uses_llm``), and ``tests/test_uasr_no_external_ai.py`` fails the build if a path to one appears.
    """

    name = "DiagnosticReflectorAgent"
    description = "Analyzes drift vectors and error logs to diagnose root causes."
    uses_llm = False

    async def _run(self, ctx: AgentContext, result: AgentResult) -> AgentResult:
        await self._report("Analyzing drift event…", 10)

        params = cast(ReflectorAgentParams, ctx.metadata or {})
        drift_data = params.get("drift_result", {})
        error_logs = params.get("error_logs", [])

        if isinstance(drift_data, dict):
            drift = DriftDetectionResult(**drift_data)
        elif isinstance(drift_data, DriftDetectionResult):
            drift = drift_data
        else:
            result.status = AgentStatus.FAILED
            result.error = "No drift_result provided in metadata"
            return result

        await self._report(f"Drift type: {drift.drift_type}, severity: {drift.severity}", 30)

        diagnosis = self._rule_based_diagnosis(drift, error_logs)

        await self._report(f"Diagnosis complete: {diagnosis.root_cause}", 90)

        result.output = {
            "diagnosis": diagnosis.model_dump(),
            "drift_type": drift.drift_type.value if drift.drift_type else "unknown",
            "severity": drift.severity.value if drift.severity else "unknown",
        }
        result.artifacts["diagnosis"] = diagnosis

        result.add_step(
            action="diagnose_drift",
            tool_name="rule_engine",
            input_summary=f"drift_type={drift.drift_type}, columns={drift.affected_columns}",
            output_summary=f"root_cause={diagnosis.root_cause}, confidence={diagnosis.confidence}",
            severity=Severity.INFO,
        )

        return result

    # ────────────────────────────────────────────────────────────────
    # Rule-based diagnosis
    # ────────────────────────────────────────────────────────────────

    def _rule_based_diagnosis(
        self,
        drift: DriftDetectionResult,
        error_logs: list,
    ) -> DiagnosisResult:
        """Pattern-match common drift scenarios without an LLM."""

        diagnosis = DiagnosisResult(drift_event_id=drift.batch_id, hypothesis=_what_changed(drift))

        if drift.drift_type == DriftType.SCHEMA:
            return self._diagnose_schema_drift(drift, diagnosis)
        elif drift.drift_type == DriftType.STATISTICAL:
            return self._diagnose_statistical_drift(drift, diagnosis)
        elif drift.drift_type == DriftType.SEMANTIC:
            return self._diagnose_semantic_drift(drift, diagnosis)
        else:
            diagnosis.root_cause = "Unknown drift type"
            diagnosis.suggested_action = "Manual investigation required"
            diagnosis.confidence = 0.2
            return diagnosis

    def _diagnose_schema_drift(
        self, drift: DriftDetectionResult, diagnosis: DiagnosisResult
    ) -> DiagnosisResult:
        dv = drift.drift_vector
        change_type = dv.get("type", "schema_change")

        if change_type == "format_change":
            diagnosis.root_cause = "Values written in another format"
            diagnosis.suggested_action = "Agree on the format with whoever sends the data."
            diagnosis.confidence = 0.85
        elif change_type == "lost_digits":
            diagnosis.root_cause = "Values rounded or cut off before they arrived"
            diagnosis.suggested_action = "Ask whoever sends the data for the full values: missing digits cannot be calculated."
            diagnosis.confidence = 0.85
        elif change_type == "type_change":
            diagnosis.root_cause = "Column type change detected in upstream source"
            diagnosis.suggested_action = (
                "Generate a CAST shim to convert new types back to expected types, "
                "or update the pipeline schema to accept new types."
            )
            diagnosis.confidence = 0.85
        else:
            added = dv.get("added", [])
            removed = dv.get("removed", [])

            if removed and not added:
                diagnosis.root_cause = "Columns removed from upstream source"
                diagnosis.suggested_action = (
                    "Generate a shim that provides default/NULL values for removed columns "
                    "to maintain downstream compatibility."
                )
                diagnosis.confidence = 0.9
            elif added and not removed:
                diagnosis.root_cause = "New columns added to upstream source"
                diagnosis.suggested_action = (
                    "Generate a column-filter shim to pass only expected columns, "
                    "and register new columns for future use."
                )
                diagnosis.confidence = 0.85
            else:
                diagnosis.root_cause = "Columns both added and removed — possible rename"
                diagnosis.suggested_action = (
                    "Generate a rename-mapping shim: map new column names to old names "
                    "for backward compatibility."
                )
                diagnosis.confidence = 0.75

        return diagnosis

    def _diagnose_statistical_drift(
        self, drift: DriftDetectionResult, diagnosis: DiagnosisResult
    ) -> DiagnosisResult:
        kl = drift.kl_divergence or 0.0
        dv = drift.drift_vector
        max_kl = dv.get("max_kl", kl)
        zeta = dv.get("threshold_zeta", 0.15)

        if "max_kl" not in dv:  # the rank test and the martingale measure no KL
            diagnosis.root_cause = "The values moved as a whole"
            diagnosis.suggested_action = "Find out why at the source, or register a new baseline."
            diagnosis.confidence = 0.8
        elif max_kl > zeta * 5:
            diagnosis.root_cause = "Severe distribution shift — possible data corruption or source switchover"
            diagnosis.suggested_action = (
                "Generate a normalization shim that clips outliers and re-scales values "
                "to match the baseline distribution. Flag for human review."
            )
            diagnosis.confidence = 0.7
        elif max_kl > zeta * 2:
            diagnosis.root_cause = "Significant distribution drift — seasonal or upstream change"
            diagnosis.suggested_action = (
                "Generate a winsorization shim to cap extreme values, "
                "then update the baseline if drift is intentional."
            )
            diagnosis.confidence = 0.8
        else:
            diagnosis.root_cause = "Mild statistical drift"
            diagnosis.suggested_action = (
                "Generate a monitoring-only shim that logs drift metrics. "
                "Consider updating the baseline."
            )
            diagnosis.confidence = 0.85

        return diagnosis

    def _diagnose_semantic_drift(
        self, drift: DriftDetectionResult, diagnosis: DiagnosisResult
    ) -> DiagnosisResult:
        diagnosis.root_cause = "Semantic meaning of data has shifted"
        diagnosis.suggested_action = (
            "Generate a semantic mapping shim that re-encodes the batch against "
            "the reference ontology, or update the reference context matrix."
        )
        diagnosis.confidence = 0.65
        return diagnosis
