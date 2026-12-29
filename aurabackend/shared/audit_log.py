"""
TRAIGA Immutable Audit Log
===========================
Append-only JSONL writer for every prompt/response that flows through the
stack. Designed to satisfy the Texas Responsible AI Governance Act
traceability requirements: every AI interaction is durably recorded with
a SHA-256 hash chain so any post-hoc tampering is detectable.

Design choices
--------------
* **Append-only**: every record is one ``json.dumps(...) + "\\n"`` write
  with ``fsync`` after each line. No update/delete code paths exist in
  this module — the file format is the contract.
* **Hash chain**: each record contains ``prev_hash`` (the SHA-256 of the
  previous serialised record) and ``record_hash`` (SHA-256 of the current
  record's stable fields). A verifier can replay the chain to detect any
  inserted, removed, or edited line.
* **Daily rotation** keyed on UTC date — one file per day per service,
  named ``audit-YYYYMMDD.jsonl``.
* **Several writers, one chain**: a gateway with several workers, or several
  services on one volume, append to the same file. Each append holds a lock on
  the file and continues from the record that is last at that moment (BUG-669).
  It first checks that its own last record is still in its place: if somebody
  removed or changed it, the chain must break there.
* **Storage assumption**: the writer points at ``AURA_AUDIT_DIR`` (default
  ``/var/log/aura/audit``), which the Helm chart mounts as a
  ``ReadWriteOnce`` PVC. Mark the underlying StorageClass ``WORM`` (e.g.
  S3 Object Lock backend) for hardware-level immutability — this module
  guarantees logical immutability; the storage layer guarantees physical.

Wire-up
-------
``service_factory.create_service`` adds ``AuditLogMiddleware`` when
``AURA_AUDIT_ENABLED=true``. The middleware records request method/path
plus the response status. To capture *prompt content*, agents call
``audit_prompt(...)`` directly from inside the LLM provider — see
``shared/llm_provider.py::_CachedProvider``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Dict, Iterator, List, Optional

try:
    import fcntl
except ImportError:  # Windows: development only, one process
    fcntl = None

logger = logging.getLogger("aura.shared.audit_log")



def _audit_enabled() -> bool:
    """Whether the audit trail is on -- the same value the production guard checks.

    BUG-305: this module parsed AURA_AUDIT_ENABLED itself (exactly "true", process
    environment only) while shared.config's production validator checked pydantic's
    ``settings.audit_enabled`` (1/yes/on/true, and the .env files). A deployment with
    AURA_AUDIT_ENABLED=1, or with the value only in a .env file, passed the guard and
    then recorded nothing. There is now one parser.
    """
    from shared.config import settings

    return bool(settings.audit_enabled)


AUDIT_ENABLED = _audit_enabled()
AUDIT_DIR = Path(os.getenv("AURA_AUDIT_DIR", "/var/log/aura/audit"))
AUDIT_SERVICE_TAG = os.getenv("AURA_SERVICE_TAG", "aura")
# Truncation guard — prompts can be huge; the audit log isn't a
# replacement for prompt-caching storage, it's a compliance artifact.
MAX_FIELD_BYTES = int(os.getenv("AURA_AUDIT_MAX_FIELD_BYTES", "16384"))


def _record(line: bytes) -> Optional[Dict[str, Any]]:
    """The record in one line of a file; None for half a line, which a crash or a full disk leaves, and for no record."""
    try:
        rec = json.loads(line)
    except ValueError:
        return None
    fields = {"ts", "service", "kind", "payload", "prev_hash", "record_hash"}
    return rec if isinstance(rec, dict) and fields <= rec.keys() else None


@contextmanager
def _only_writer(fh: BinaryIO) -> Iterator[None]:
    """Unlocks explicitly. Closing the file isn't enough: a process that was forked meanwhile has it
    open too, and every request would wait for the log until that process ends (BUG-733)."""
    if fcntl is None:
        yield
        return
    fcntl.flock(fh, fcntl.LOCK_EX)
    try:
        yield
    finally:
        fcntl.flock(fh, fcntl.LOCK_UN)


class _AuditWriter:
    """Append-only writer with hash chain + daily rotation."""

    def __init__(self, base_dir: Path, service_tag: str) -> None:
        self._base_dir = base_dir
        self._service_tag = service_tag
        self._lock = threading.Lock()
        self._current_day: Optional[str] = None
        self._current_path: Optional[Path] = None
        self._prev_hash: str = ""
        self._end = 0  # where this writer's last record ends in the file
        # BUG-118: a write that fails must not silently vanish from the
        # chain. Count it here and stamp the next successful record with
        # how many were dropped immediately before it, so a gap is
        # detectable after the fact instead of the chain looking clean.
        self._dropped_since_last_success: int = 0

    # ── Path resolution ───────────────────────────────────────────────

    def _path_for(self, day: str) -> Path:
        return self._base_dir / f"audit-{self._service_tag}-{day}.jsonl"

    def _rotate_if_needed(self, now: datetime) -> None:
        day = now.strftime("%Y%m%d")
        if day == self._current_day:
            return
        self._current_day = day
        self._current_path = self._path_for(day)
        self._prev_hash, self._end = "", 0
        self._base_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _last_hash(fh: BinaryIO, end: int) -> str:
        """The hash of the last record before ``end``, read backwards: a day's file can be large."""
        chunk = 8192
        while True:
            start = max(0, end - chunk)
            fh.seek(start)
            lines = fh.read(end - start).split(b"\n")
            for line in reversed(lines[1:] if start else lines):  # the first may be cut
                rec = _record(line)
                if rec is not None:
                    return rec["record_hash"]
            if start == 0:
                return ""
            chunk *= 2

    # ── Public append ─────────────────────────────────────────────────

    def append(self, kind: str, payload: Dict[str, Any]) -> None:
        if not AUDIT_ENABLED:
            return
        now = datetime.now(timezone.utc)
        truncated_payload = {k: _truncate(v) for k, v in payload.items()}
        with self._lock:
            try:
                self._rotate_if_needed(now)
                assert self._current_path is not None  # rotate sets it
                with self._current_path.open("a+b") as fh, _only_writer(fh):
                    size = fh.seek(0, os.SEEK_END)
                    if size != self._end:
                        if self._last_hash(fh, self._end) == self._prev_hash:
                            self._prev_hash = self._last_hash(fh, size)
                        else:
                            logger.error("audit log %s: the last record of this service was removed or changed",
                                         self._current_path)
                        fh.seek(max(0, size - 1))
                        if fh.read(1) not in (b"", b"\n"):  # BUG-677: half a line; the next record gets its own
                            size += fh.write(b"\n")

                    # Stable fields hashed in defined order so the chain is
                    # reproducible by any verifier (don't rely on dict ordering).
                    stable_record = {
                        "ts": now.isoformat(),
                        "service": self._service_tag,
                        "kind": kind,
                        "payload": truncated_payload,
                        "prev_hash": self._prev_hash,
                    }
                    # Only add the key when non-zero so a clean run's hash format
                    # (and verify_chain's stable-field set) stays unchanged.
                    if self._dropped_since_last_success:
                        stable_record["gap_before"] = self._dropped_since_last_success
                    digest = hashlib.sha256(
                        json.dumps(stable_record, sort_keys=True, separators=(",", ":")).encode("utf-8")
                    ).hexdigest()
                    line = json.dumps({**stable_record, "record_hash": digest}, separators=(",", ":")).encode("utf-8")
                    fh.write(line + b"\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                    self._prev_hash, self._end = digest, size + len(line) + 1
                self._dropped_since_last_success = 0
            except OSError as exc:
                # An audit-write failure must NOT crash the request path,
                # but we surface it loudly — TRAIGA gaps are reportable —
                # and remember it so the next successful record carries
                # proof a gap happened (see gap_before above).
                logger.error("audit log append failed: %s", exc)
                self._dropped_since_last_success += 1


def _truncate(v: Any) -> Any:
    if isinstance(v, str) and len(v.encode("utf-8")) > MAX_FIELD_BYTES:
        return v.encode("utf-8")[:MAX_FIELD_BYTES].decode("utf-8", errors="ignore") + "…[truncated]"
    if isinstance(v, dict):
        return {k: _truncate(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_truncate(x) for x in v]
    return v


# ── Module-level singleton + helpers ──────────────────────────────────

_writer: Optional[_AuditWriter] = None
_writer_lock = threading.Lock()


def get_writer() -> _AuditWriter:
    global _writer
    if _writer is None:
        with _writer_lock:
            if _writer is None:
                _writer = _AuditWriter(AUDIT_DIR, AUDIT_SERVICE_TAG)
    return _writer


def audit_request(method: str, path: str, status: int, request_id: str = "", user: str = "") -> None:
    """Record one HTTP request — emitted by AuditLogMiddleware."""
    get_writer().append("request", {
        "method": method, "path": path, "status": status,
        "request_id": request_id, "user": user,
    })


def audit_prompt(provider: str, model: str, prompt: str, response: Optional[str], cached: bool) -> None:
    """Record one LLM call — emitted from the provider boundary."""
    get_writer().append("llm_call", {
        "provider": provider, "model": model, "cached": cached,
        "prompt": prompt, "response": response or "",
    })


def audit_event(kind: str, payload: Dict[str, Any]) -> None:
    """Record an arbitrary structured event (drift detection, recovery, etc.)."""
    get_writer().append(kind, payload)


def audit_human_override(ai_record_hash: str, human_auditor_id: str, rationale: str, approved: bool) -> None:
    """
    PCAOB AS 1215 Compliance: Documenting Contradictions.
    Records a human auditor's explicit override or approval of an autonomous AI finding.
    The original AI finding's record_hash is immutably linked here, ensuring both
    the AI's initial assessment and the human's professional judgment are preserved.
    """
    get_writer().append("human_override", {
        "original_finding_hash": ai_record_hash,
        "human_auditor_id": human_auditor_id,
        "action": "approved" if approved else "overridden",
        "rationale": rationale,
    })


# ── Verifier (used by the auditor sidecar / CLI) ──────────────────────

def verify_chain(path: Path) -> Dict[str, Any]:
    """Re-walk the file and confirm every record_hash matches its stable
    fields and chains correctly to its predecessor. Returns a report.

    Also surfaces BUG-118 ``gap_before`` markers (a prior write that
    failed) as ``gaps``, distinct from ``failures`` — a gap is an honest,
    hash-chain-consistent record of a dropped write, not tampering, so it
    must not flip ``ok`` to False on its own.
    """
    prev = ""
    line_no = 0
    failures = []
    gaps = []
    with path.open("rb") as fh:
        for raw in fh:
            line_no += 1
            if not raw.strip():
                continue
            rec = _record(raw)
            if rec is None:
                failures.append({"line": line_no, "error": "not a record"})
                continue
            stable_keys = ["ts", "service", "kind", "payload", "prev_hash"]
            if "gap_before" in rec:
                stable_keys.append("gap_before")
                gaps.append({"line": line_no, "dropped_records": rec["gap_before"]})
            stable = {k: rec[k] for k in stable_keys}
            expected = hashlib.sha256(
                json.dumps(stable, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            if rec.get("record_hash") != expected:
                failures.append({"line": line_no, "error": "record_hash mismatch"})
            if rec.get("prev_hash") != prev:
                failures.append({"line": line_no, "error": "prev_hash mismatch"})
            prev = rec.get("record_hash", "")
    return {
        "path": str(path), "lines": line_no, "failures": failures,
        "gaps": gaps, "ok": not failures,
    }


# ── Sprint 19 — TRAIGA Federation: Merkle audit log helpers ──────────
#
# The existing per-record SHA-256 chain stays untouched on the hot
# append path (every audit_request / audit_prompt / audit_event call
# still flushes a single line + the chain digest). The Merkle tree
# is computed on demand from the day's JSONL — typically once per
# STH publication, not per append — so the hot path overhead stays
# at zero. The Merkle root over a day's record hashes is the
# cryptographic anchor that two organisations can independently
# verify: an auditor at org B holding only (record_hash, proof, STH)
# can confirm record inclusion in AURA's audit chain at org A
# without trusting either party.


def _audit_path_for_day(day: str, service_tag: Optional[str] = None) -> Path:
    """Resolve the daily JSONL path for a given UTC day and service.

    Defaults to ``AUDIT_SERVICE_TAG`` (whatever service is asking).
    Auditors / sidecar verifiers pass an explicit ``service_tag`` to
    inspect another service's log.
    """
    tag = service_tag or AUDIT_SERVICE_TAG
    return AUDIT_DIR / f"audit-{tag}-{day}.jsonl"


def read_day_record_hashes(day: str, service_tag: Optional[str] = None) -> List[str]:
    """Return the ordered list of ``record_hash`` values for a day.

    Skips blank lines + malformed records (returning what's intact —
    a tampered line that fails JSON parse should NOT block the rest
    of the day's records from being indexed). Caller can detect
    tampering by comparing this list's length against the chain
    walk in ``verify_chain``.
    """
    path = _audit_path_for_day(day, service_tag)
    if not path.exists():
        return []
    hashes: List[str] = []
    try:
        with path.open("rb") as fh:
            for raw in fh:
                if not raw.strip():
                    continue
                rec = _record(raw)
                if rec is not None:
                    hashes.append(rec["record_hash"])
    except OSError as exc:
        logger.warning("read_day_record_hashes failed for %s: %s", path, exc)
    return hashes


def daily_merkle_root(day: str, service_tag: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Compute today's Merkle Tree Hash over the day's record hashes.

    Returns ``{tree_size, root_hash_hex, day, service_tag}`` or
    ``None`` when the day's file doesn't exist / is empty. The
    root is the cryptographic commitment an STH publication
    references.

    Each record_hash from the JSONL is treated as the SHA-256 of
    the line's stable fields (already produced by ``_AuditWriter``).
    We re-hash it through ``merkle.leaf_hash`` to apply RFC 6962's
    leaf prefix (0x00) before constructing the tree — this is
    REQUIRED to prevent second-preimage attacks where an attacker
    finds two record_hash values whose concatenation collides with
    a third record_hash.
    """
    from .merkle import build_tree_root, leaf_hash

    hashes = read_day_record_hashes(day, service_tag)
    if not hashes:
        return None
    leaves = [leaf_hash(h.encode("utf-8")) for h in hashes]
    root = build_tree_root(leaves)
    return {
        "day": day,
        "service_tag": service_tag or AUDIT_SERVICE_TAG,
        "tree_size": len(hashes),
        "root_hash_hex": root.hex(),
    }


def inclusion_proof_for_record(
    record_hash: str,
    day: Optional[str] = None,
    service_tag: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Build a Merkle inclusion proof for ``record_hash`` in its day's
    tree.

    When ``day`` is None the helper searches today's file first, then
    walks backward through the last 30 daily files looking for the
    record. Returns ``None`` if the record isn't found in that window
    — caller falls back to a 404 on the HTTP surface.

    Returns ``{day, service_tag, tree_size, leaf_index, proof_hex,
    root_hash_hex}`` on success. ``proof_hex`` is a list of 64-char
    hex-encoded sibling hashes ordered from leaf-level to root-level
    (the order ``merkle.verify_inclusion`` consumes them).
    """
    from .merkle import build_tree_root, inclusion_proof, leaf_hash

    candidate_days: List[str] = []
    if day is not None:
        candidate_days.append(day)
    else:
        now = datetime.now(timezone.utc)
        for offset in range(0, 30):
            d = (now - _days(offset)).strftime("%Y%m%d")
            candidate_days.append(d)

    for d in candidate_days:
        hashes = read_day_record_hashes(d, service_tag)
        if record_hash not in hashes:
            continue
        idx = hashes.index(record_hash)
        leaves = [leaf_hash(h.encode("utf-8")) for h in hashes]
        proof = inclusion_proof(leaves, idx)
        root = build_tree_root(leaves)
        return {
            "day": d,
            "service_tag": service_tag or AUDIT_SERVICE_TAG,
            "tree_size": len(hashes),
            "leaf_index": idx,
            "proof_hex": [p.hex() for p in proof],
            "root_hash_hex": root.hex(),
        }
    return None


def _days(n: int):
    """Tiny helper — `timedelta(days=n)`. Inlined here to keep the
    audit_log module's import list narrow."""
    from datetime import timedelta
    return timedelta(days=n)
