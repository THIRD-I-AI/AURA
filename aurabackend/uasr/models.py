"""
UASR Data Models
=================
Pydantic models for API contracts and SQLAlchemy models for persistence.
"""
from __future__ import annotations

import hashlib
import json
import os
import re

# Re-use the metadata store's Base so all tables live in the same DB
import sys
import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field
from sqlalchemy import JSON, Boolean, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from metadata_store.db import Base, NaiveUTCDateTime

# ────────────────────────────────────────────────────────────────────
# Enums
# ────────────────────────────────────────────────────────────────────

class DriftType(str, Enum):
    SCHEMA = "schema"           # columns added/removed/renamed
    STATISTICAL = "statistical" # distribution shift (KL > ζ)
    SEMANTIC = "semantic"       # embedding distance exceeds threshold
    MISSING = "missing"         # expected source not delivering
    # BUG-568: data-quality drift, each compared with the baseline.
    NULL_RATE = "null_rate"     # a column's null rate rose beyond sampling noise
    VOLUME = "volume"           # row count far outside the baseline's
    DUPLICATE = "duplicate"     # more repeated rows than the baseline explains


class DriftSeverity(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class RecoveryStatus(str, Enum):
    DETECTED = "detected"
    DIAGNOSING = "diagnosing"
    GENERATING_SHIM = "generating_shim"
    VALIDATING = "validating"
    PENDING_APPROVAL = "pending_approval"  # S41: validated, held for human review
    APPROVED = "approved"                  # S41: human approved → deploy
    REJECTED = "rejected"                  # S41: human rejected
    DEPLOYED = "deployed"
    ESCALATED = "escalated"                # S41: rejected/unhealable → needs a human
    FAILED = "failed"
    ROLLED_BACK = "rolled_back"


class RecoveryMode(str, Enum):
    """S41: how aggressively the recovery loop may deploy a validated shim.

    AUTO         — the risk policy decides: only deterministic *template*
                   shims at low/medium severity auto-deploy; everything else
                   is held for human approval.
    SUPERVISED   — every validated shim waits for human approval.
    MONITOR_ONLY — never deploy; detect, diagnose, and recommend only.
    """

    AUTO = "auto"
    SUPERVISED = "supervised"
    MONITOR_ONLY = "monitor_only"


# ────────────────────────────────────────────────────────────────────
# SQLAlchemy ORM — persisted in metadata DB
# ────────────────────────────────────────────────────────────────────

class DriftEvent(Base):
    """One detected drift event."""
    __tablename__ = "uasr_drift_events"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex[:16])
    source_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    drift_type: Mapped[str] = mapped_column(String(32), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False, default="medium")
    kl_divergence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    cosine_distance: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    drift_vector: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    details: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(NaiveUTCDateTime, default=lambda: datetime.now(timezone.utc))


class RecoveryRecord(Base):
    """Tracks a single recovery attempt end-to-end."""
    __tablename__ = "uasr_recovery_records"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex[:16])
    drift_event_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # S41: denormalized so the approval queue can deploy the held shim back to
    # the right source without re-joining the drift event.
    source_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="detected")
    diagnosis: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    shim_code: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    shim_language: Mapped[str] = mapped_column(String(16), default="python")
    # S41: drives the risk gate + shown in the approval queue.
    generation_method: Mapped[str] = mapped_column(String(16), default="template")
    validation_passed: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    post_kl_divergence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    latency_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # S41: human decision on a held (PENDING_APPROVAL) recovery.
    decided_by: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    decision_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(NaiveUTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(NaiveUTCDateTime, default=lambda: datetime.now(timezone.utc))
    completed_at: Mapped[Optional[datetime]] = mapped_column(NaiveUTCDateTime, nullable=True)


class RepairWatch(Base):
    """The post-heal canary of one proven repair deployed for one source (ADR-002
    safety net steps 2 and 3: the watch state is durable, so a restart can neither
    forget a watch nor bring back a repair the canary rolled back)."""
    __tablename__ = "uasr_repair_watches"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex[:16])
    source_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    # The RecoveryRecord of the batch that first applied the repair.
    recovery_id: Mapped[str] = mapped_column(String(64), nullable=False)
    repair_type: Mapped[str] = mapped_column(String(16), nullable=False)
    column_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # What pins the repair down beyond its column: the old name, "from->to" types, the factor.
    param: Mapped[str] = mapped_column(Text, nullable=False)
    proof: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    # watching | deployed (kept after N clean batches) | rolled_back
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="watching")
    batches_seen: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    batches_required: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(NaiveUTCDateTime, default=lambda: datetime.now(timezone.utc))
    decided_at: Mapped[Optional[datetime]] = mapped_column(NaiveUTCDateTime, nullable=True)


class RepairProposal(Base):
    """A repair a batch supports but cannot prove, waiting for a person (ADR-002 phase 2c).

    One row per source and repair: a feed that sends the same unit change every day files it once and counts the
    batches. Approving it authorizes exactly this repair for exactly this source; every heal still proves it on its
    own batch (``RecoveryLoop.prove_repairs``), the canary still watches it, and a revoke ends it.

    Only batches write this row, and people only add to ``decisions``, so neither can undo the other. Where the
    proposal stands is not stored: it is read from the two (``repair_proposals.status_of``)."""
    __tablename__ = "uasr_repair_proposals"
    __table_args__ = (UniqueConstraint("source_id", "repair_type", "column_name", "param",
                                       name="uq_uasr_repair_proposals_repair"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex[:16])
    source_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    repair_type: Mapped[str] = mapped_column(String(16), nullable=False)
    column_name: Mapped[str] = mapped_column(Text, nullable=False)
    # What pins the repair down beyond its column: the factor, as ``repair_canary.repair_signature`` writes it.
    param: Mapped[str] = mapped_column(String(64), nullable=False)
    proof: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    times_seen: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    rows_held: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_batch_id: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # the caller's, of any length
    last_recovery_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(NaiveUTCDateTime, default=lambda: datetime.now(timezone.utc))
    last_seen_at: Mapped[datetime] = mapped_column(NaiveUTCDateTime, default=lambda: datetime.now(timezone.utc))
    decisions: Mapped[List["RepairDecision"]] = relationship(order_by="RepairDecision.seq", lazy="selectin")


class RepairDecision(Base):
    """One decision a person made on a proposal: approved, rejected or revoked.

    Rows are added and never changed, except that ``ledger_hash`` is filled in once the audit ledger has the decision.
    ``seq`` numbers a proposal's decisions, so of two made at once only one is taken."""
    __tablename__ = "uasr_repair_decisions"
    __table_args__ = (UniqueConstraint("proposal_id", "seq", name="uq_uasr_repair_decisions_seq"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex[:16])
    proposal_id: Mapped[str] = mapped_column(ForeignKey("uasr_repair_proposals.id"), nullable=False)
    source_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    decided_by: Mapped[str] = mapped_column(Text, nullable=False)
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    decided_at: Mapped[datetime] = mapped_column(NaiveUTCDateTime, nullable=False)
    # An approval lapses (the feed's unit and currency are vouched for for a while, not for ever) and holds only against
    # the baseline it was given for (``ColumnDistribution.identity``). Null on the other decisions.
    expires_at: Mapped[Optional[datetime]] = mapped_column(NaiveUTCDateTime, nullable=True)
    baseline: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    proof_sha256: Mapped[str] = mapped_column(String(80), nullable=False)  # of the proof the person had before them
    ledger_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)


class DistributionSnapshot(Base):
    """Column-level distribution baseline for drift comparison."""
    __tablename__ = "uasr_distribution_snapshots"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex[:16])
    source_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    column_name: Mapped[str] = mapped_column(String(255), nullable=False)
    histogram: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)  # {bins, counts}
    mean: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    std: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    null_rate: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    distinct_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    sample_size: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(NaiveUTCDateTime, default=lambda: datetime.now(timezone.utc))


class BatchEmbeddingRecord(Base):
    """Stores per-batch semantic embeddings for the Reference Context Matrix."""
    __tablename__ = "uasr_batch_embeddings"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex[:16])
    source_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    batch_id: Mapped[str] = mapped_column(String(128), nullable=False)
    vector: Mapped[List[float]] = mapped_column(JSON, default=list)
    embedding_model: Mapped[str] = mapped_column(String(128), default="hash-projection-256")
    is_reference: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(NaiveUTCDateTime, default=lambda: datetime.now(timezone.utc))


class HealingMetric(Base):
    """Tracks the Universal Healing Coefficient (Hᵤ) over time."""
    __tablename__ = "uasr_healing_metrics"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex[:16])
    domain: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    period_start: Mapped[datetime] = mapped_column(NaiveUTCDateTime, nullable=False)
    period_end: Mapped[datetime] = mapped_column(NaiveUTCDateTime, nullable=False)
    total_drift_events: Mapped[int] = mapped_column(Integer, default=0)
    resolved_anomalies: Mapped[int] = mapped_column(Integer, default=0)
    avg_latency_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    recovery_rate: Mapped[float] = mapped_column(Float, default=0.0)
    hu_score: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(NaiveUTCDateTime, default=lambda: datetime.now(timezone.utc))


# ────────────────────────────────────────────────────────────────────
# Pydantic API models
# ────────────────────────────────────────────────────────────────────

class ColumnDistribution(BaseModel):
    column_name: str
    histogram: Dict[str, Any] = Field(default_factory=dict)
    mean: Optional[float] = None
    std: Optional[float] = None
    null_rate: Optional[float] = None
    distinct_count: Optional[int] = None
    sample_size: Optional[int] = None
    # BUG-572: the Python kind of the column's values ("int", "float", "str",
    # "bool", ... or "mixed"), so a retype is visible without a schema snapshot.
    # None on a baseline recorded before it existed: never compared.
    value_kind: Optional[str] = None
    # BUG-573: what the column IS, inferred once from the baseline's own values
    # (and its declared type): "identifier", "date" or "measure". Identifiers and
    # dates carry no distribution to compare -- a sequential id or a date moves past
    # the baseline's range on every batch -- so they skip statistical and semantic
    # drift and get the checks that fit them instead. None on a distribution not
    # built from a registered baseline: treated as a measure, as before.
    role: Optional[str] = None
    # BUG-573: the value shapes (e.g. "A-9" for ORD-0001234, "9999-99-99" for a date)
    # an identifier or date column's baseline holds; a batch value of any other shape
    # is a format change. None when the baseline shows no stable format.
    value_format: Optional[List[str]] = None
    # BUG-573: for an integer identifier spread thinly over a large range (a keyed
    # customer id), the largest magnitude a value may take. Such a column is unique
    # but cannot be told apart from a wide integer measure by its values alone, so
    # a value far past the baseline's range (a x10**n unit bug) still alarms.
    value_bound: Optional[float] = None
    # BUG-575: the most decimal places any value of a numeric column has (170.3 -> 1),
    # when the column is recorded to a fixed precision; None when its values carry a
    # float's full digits (more than _RECORDED_DECIMALS), which pins nothing down. A
    # rescale must restore values of the column's own precision.
    decimals: Optional[int] = None
    # BUG-660: the share of the values that are that long, where ``decimals`` is None. Full-digit measurements all are;
    # a computed amount only now and then, and then a batch without one has not lost any digits.
    full_digits: Optional[float] = None
    # BUG-722: how a text column writes its numbers ("05d" for 01917, ".2f" for 48.00; ``number_text.writing_rules``).
    # Without it a number that arrives in the column is not turned back into text: the zeros it lost would be missing.
    # None for a column that is not text, and on a baseline recorded before it existed.
    written_as: Optional[List[str]] = None
    # BUG-724: which digits a numeric column uses (``lost_digits.digits_used``): a load whose numbers no longer use them
    # was rounded on the way. None on a baseline recorded before it existed: not compared.
    digits: Optional[Dict[str, List[int]]] = None

    def identity(self) -> str:
        """The name of exactly these statistics: what an approval is given for (``repair_proposals``). The same
        baseline registered again has the same name, and any other one has another."""
        text = json.dumps(self.model_dump(exclude_none=True), sort_keys=True, default=str)
        return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


class BatchPayload(BaseModel):
    """Incoming micro-batch for drift detection."""
    source_id: str
    batch_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    columns: List[str] = Field(default_factory=list)
    rows: List[Dict[str, Any]] = Field(default_factory=list)
    schema_snapshot: Optional[Dict[str, Any]] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)


def infer_schema_snapshot(rows: List[Dict[str, Any]], columns: List[str]) -> Dict[str, str]:
    """Type name per column, taken from the first non-null value in the batch.

    BUG-415: the snapshot used to come from the first row alone, so a null there made
    the column look removed and a whole-number value made a float column look retyped.
    A column that is null in every row is "unknown". JSON does not distinguish 10 from
    10.0, so a parsed int or float is reported as "number".
    """
    snapshot: Dict[str, str] = {}
    for col in columns:
        value = next((r[col] for r in rows if r.get(col) is not None), None)
        if value is None:
            snapshot[col] = "unknown"
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            snapshot[col] = "number"
        else:
            snapshot[col] = type(value).__name__
    return snapshot


def set_transformed_rows(batch: "BatchPayload", rows: List[Dict[str, Any]]) -> None:
    """Replace a batch's rows with shim output and keep its schema in step.

    BUG-416: the snapshot describes the rows it was computed from. Carried over
    unchanged after a shim renamed or retyped a column, it made the detector report
    the original schema drift again whatever the shim had done.
    """
    changed = rows != batch.rows
    batch.rows = rows
    if not rows:
        return
    batch.columns = list(dict.fromkeys(k for r in rows for k in r))
    if changed and batch.schema_snapshot:
        batch.schema_snapshot = infer_schema_snapshot(rows, batch.columns)


def schema_types_match(a: str, b: str) -> bool:
    """Whether two snapshot type names describe the same column type.

    "unknown" matches anything and "number" matches int or float; int against float
    is still a change, because a caller that names them explicitly means it.
    """
    numeric = {"int", "float", "number"}
    return a == b or "unknown" in (a, b) or ("number" in (a, b) and a in numeric and b in numeric)


class DriftDetectionResult(BaseModel):
    source_id: str
    batch_id: str
    drift_detected: bool = False
    drift_type: Optional[DriftType] = None
    severity: Optional[DriftSeverity] = None
    kl_divergence: Optional[float] = None
    cosine_distance: Optional[float] = None
    affected_columns: List[str] = Field(default_factory=list)
    drift_vector: Dict[str, Any] = Field(default_factory=dict)
    details: str = ""
    # BUG-568: every drift type found, in check order. drift_type / severity /
    # drift_vector / details above stay the FIRST hit, so existing callers see
    # what they always saw; drift_vectors holds each finding keyed by type value.
    drift_types: List[DriftType] = Field(default_factory=list)
    drift_vectors: Dict[str, Dict[str, Any]] = Field(default_factory=dict)


class DiagnosisResult(BaseModel):
    drift_event_id: str
    root_cause: str = ""
    hypothesis: str = ""
    suggested_action: str = ""
    confidence: float = 0.0


# The second line of a template shim's docstring says what it does to the data. That sentence is what a
# person decides on, and two shims with the same one are the same repair (BUG-644, BUG-653).
_EFFECT = re.compile(r'\A"""[^\n]*\nEffect: ([^\n]+)\n')
NO_CHANGE = "Changes nothing"


def shim_effect(shim_code: Optional[str]) -> Optional[str]:
    """What a shim does to the data, in a sentence. None for code that does not say."""
    match = _EFFECT.match(shim_code or "")
    return match.group(1) if match else None


class ShimResult(BaseModel):
    recovery_id: str
    shim_code: str = ""
    language: str = "python"
    # S41: which generator produced the shim — drives the risk gate.
    # "template" = deterministic; the actuator's own templates are not proven on
    # the data, so it marks them requires_human_review (ADR-002 phase 2a).
    # "fallback" / "cross_source_borrowed" (and "llm", which nothing produces any more) = never deployed
    # automatically.
    generation_method: str = "template"
    validation_passed: Optional[bool] = None  # None until the sandbox has run it: a held shim never is
    post_kl_divergence: Optional[float] = None
    deployed: bool = False
    error: Optional[str] = None
    # Drift-type routing: set when the actuator decided this drift must not
    # be auto-transformed (e.g. a severe location shift) and produced a
    # no-op audit shim instead. The recovery loop skips validation and
    # routes straight to the S41 PENDING_APPROVAL queue -- see
    # actuator_agent._location_shift_reason.
    requires_human_review: bool = False
    escalation_reason: Optional[str] = None


class QuarantinedRow(BaseModel):
    """ADR-002: a row held aside, exactly as it arrived, because no proven rule covers it."""
    index: int          # position in the batch, so returned + quarantined rows account for every row
    row: Dict[str, Any]
    reason: str


class ProvenRepair(BaseModel):
    """ADR-002: a repair applied because the data proved it; ``proof`` is that evidence."""
    type: str           # rename | retype | new_column | rescale
    column: str
    proof: Dict[str, Any] = Field(default_factory=dict)


class ProvenHealPlan(BaseModel):
    """What the proven-repair rules did to one batch (ADR-002, phase 2a item 1).

    ``rows`` and ``quarantined_rows`` partition the batch: each input row is in exactly
    one of them. ``unproven`` lists the batch-level faults no rule could prove; when it
    is non-empty every row is quarantined. ``alerts`` are the detection-only findings
    (null spike, volume, duplicates), which change no row but leave the run degraded.
    """
    rows: List[Dict[str, Any]] = Field(default_factory=list)
    quarantined_rows: List[QuarantinedRow] = Field(default_factory=list)
    repairs: List[ProvenRepair] = Field(default_factory=list)
    alerts: List[Dict[str, Any]] = Field(default_factory=list)
    unproven: List[str] = Field(default_factory=list)
    # Repairs the batch supports and does not prove (BUG-622: a unit change that a conversion by a rate near it would
    # explain too): the batch is held as unproven and these are returned as ``proposed_repairs``.
    proposals: List[ProvenRepair] = Field(default_factory=list)
    # What the post-heal canary reads (uasr/repair_canary.py); internal, never serialised.
    canary_evidence: Dict[str, Any] = Field(default_factory=dict, exclude=True)

    @property
    def healed(self) -> bool:
        # An empty result is not a heal: a batch whose every row was held aside healed nothing.
        has_rows = bool(self.rows) or not self.quarantined_rows
        return not self.unproven and not self.alerts and has_rows

    @property
    def degraded(self) -> bool:
        return bool(self.quarantined_rows or self.alerts or self.unproven)

    @property
    def all_proposed(self) -> bool:
        """Whether every fault that holds the batch has its repair among ``proposals``. Each of those has one entry in
        ``unproven``, but for an approved one: that is held back by something else."""
        return 0 < len(self.unproven) == sum(not r.proof.get("approval") for r in self.proposals)


class StandingRepairs(BaseModel):
    """What the repairs a person approved for a source did to one batch."""
    due: int = 0             # how many had to run on it
    applied: int = 0         # how many did
    wrong_rows: Any = None   # the output of one that did not return one row per row
    ended: List[str] = Field(default_factory=list)  # the code of those the source no longer needs


class RecoveryLoopResult(BaseModel):
    drift_event_id: str
    recovery_id: str
    status: RecoveryStatus
    diagnosis: Optional[DiagnosisResult] = None
    shim: Optional[ShimResult] = None
    total_latency_seconds: float = 0.0
    # S18.1b: when use_causal_rl_evaluator is on, the evaluator's
    # audit artifact is attached so the operator can see which
    # candidates were considered and why the winner was chosen.
    evaluation_artifact: Optional[Dict[str, Any]] = None


class HealingReport(BaseModel):
    domain: str
    period: str
    total_drift_events: int = 0
    resolved_anomalies: int = 0
    recovery_rate: float = 0.0
    avg_latency_seconds: float = 0.0
    hu_score: float = 0.0
    trend: List[Dict[str, Any]] = Field(default_factory=list)
