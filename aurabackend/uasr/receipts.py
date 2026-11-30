"""Signed receipts: cryptographic proof of what UASR did to one batch.

A receipt binds, with an Ed25519 signature and a record in the tenant's hash-chained audit ledger
(``shared/audit_ledger``):

- fingerprints of the rows exactly as SENT, the rows RETURNED and the rows QUARANTINED, so anyone
  holding the data can check that the receipt describes it and nothing else;
- the repairs that were applied (or, in ``quarantine_only`` mode, only proposed), each with the
  digest of the proof the batch itself supplied;
- why every held row was held;
- the canary's decisions: repairs it opened a watch on, kept, or rolled back.

It does not contain the rows. Verification needs only the signing key list (``GET /uasr/receipts/keys``)
and, to tie a receipt to data, the rows themselves. ``cert_hash`` in the ledger record is the hash of
the receipt body, and the signature covers the body and the ledger link together, so neither can be
swapped. The keys are rotated and revoked through ``shared/receipt_keys.py``.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from shared import audit_ledger
from shared.receipt_keys import Keyring, default_keyring
from shared.receipt_keys import verify as verify_signature

RECEIPT_VERSION = 1
KIND = "uasr.heal"


def _finite(obj: Any) -> Any:
    """``obj`` with NaN and infinities spelled as strings: they have no JSON form, and a batch
    may carry them."""
    if isinstance(obj, float) and not math.isfinite(obj):
        return "NaN" if math.isnan(obj) else ("Infinity" if obj > 0 else "-Infinity")
    if isinstance(obj, dict):
        return {k: _finite(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_finite(v) for v in obj]
    return obj


def canonical_bytes(obj: Any) -> bytes:
    """The one byte form that is hashed and signed: sorted keys, no spaces, UTF-8."""
    try:
        text = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                          allow_nan=False, default=str)
    except ValueError:
        text = json.dumps(_finite(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                          allow_nan=False, default=str)
    return text.encode("utf-8")


def sha256_of(obj: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_bytes(obj)).hexdigest()


def rows_sha256(rows: Iterable[Any]) -> str:
    """Fingerprint of a list of rows: SHA-256 over each row's canonical form followed by a newline,
    in order. Row by row, so a large batch is never serialised as one string."""
    digest = hashlib.sha256()
    for row in rows:
        digest.update(canonical_bytes(row))
        digest.update(b"\n")
    return "sha256:" + digest.hexdigest()


async def rows_sha256_async(rows: List[Any], every: int = 1000) -> str:
    """``rows_sha256`` that hands the event loop back every ``every`` rows: one worker serves every
    tenant, and hashing a large batch in one go would stall them all."""
    digest = hashlib.sha256()
    for i, row in enumerate(rows):
        digest.update(canonical_bytes(row))
        digest.update(b"\n")
        if i % every == every - 1:
            await asyncio.sleep(0)
    return "sha256:" + digest.hexdigest()


def _repairs(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [{"type": r.get("type"), "column": r.get("column"),
             "proof_sha256": sha256_of(r.get("proof") or {})} for r in items or []]


def _watches(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    keep = ("type", "column", "param", "status", "reason")
    return [{k: w.get(k) for k in keep} for w in items or []]


def build_body(*, tenant_id: str, source_id: str, batch_id: str, mode: str, sent_count: int,
               sent_sha256: str, rows_digest: str, quarantined_digest: str,
               response: Dict[str, Any]) -> Dict[str, Any]:
    rows = response.get("rows") or []
    held = response.get("quarantined_rows") or []
    applied = response.get("repairs") or []
    reasons = Counter(str(q.get("reason", "")) for q in held)
    canary = response.get("canary") or {}
    return {
        "v": RECEIPT_VERSION,
        "kind": KIND,
        "receipt_id": "uasr_" + uuid.uuid4().hex[:20],
        "issued_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tenant_id": tenant_id,
        "source_id": source_id,
        "batch_id": batch_id,
        "mode": mode,
        "outcome": {
            "status": response.get("status"), "healed": bool(response.get("healed")),
            "degraded": bool(response.get("degraded")),
            "drift_detected": bool(response.get("drift_detected")),
            "drift_type": response.get("drift_type"),
        },
        "counts": {
            "sent": sent_count,
            "clean": 0 if applied else len(rows),
            "repaired": len(rows) if applied else 0,
            "quarantined": len(held),
        },
        "input_sha256": sent_sha256,
        "rows_sha256": rows_digest,
        "quarantined_sha256": quarantined_digest,
        "repairs": _repairs(applied),
        "proposed_repairs": _repairs(response.get("proposed_repairs")),
        "quarantine_reasons": [{"reason": r, "count": n} for r, n in sorted(reasons.items())],
        "alerts": _finite(response.get("alerts") or []),
        "canary": {name: _watches(canary.get(name)) for name in ("opened", "kept", "rolled_back")},
    }


async def issue_receipt(*, tenant_id: str, source_id: str, batch_id: str, mode: str, sent_count: int,
                        sent_sha256: str, response: Dict[str, Any],
                        keyring: Optional[Keyring] = None) -> Dict[str, Any]:
    """Build, chain and sign the receipt of one heal. Raises if it cannot be chained or signed:
    the caller reports that as a missing receipt rather than returning a signature it could not back."""
    ring = keyring or default_keyring()
    body = build_body(tenant_id=tenant_id, source_id=source_id, batch_id=batch_id, mode=mode,
                      sent_count=sent_count, sent_sha256=sent_sha256,
                      rows_digest=await rows_sha256_async(response.get("rows") or []),
                      quarantined_digest=await rows_sha256_async(response.get("quarantined_rows") or []),
                      response=response)
    kid, _ = ring.current()
    body_hash = sha256_of(body)
    record = await audit_ledger.append_audit_with_retry(
        tenant_id=tenant_id, kind=KIND, subject_id=source_id, subject_type="uasr_source",
        preparer_id="uasr", cert_hash=body_hash, input_fingerprint=body["input_sha256"],
        payload={"receipt_id": body["receipt_id"], "batch_id": batch_id, "mode": mode,
                 "counts": body["counts"], "kid": kid},
    )
    ledger = {"seq": record.seq, "ts": record.ts, "prev_hash": record.prev_hash,
              "record_hash": record.record_hash, "cert_hash": body_hash}
    signed_kid, signature = ring.sign(canonical_bytes({"body": body, "ledger": ledger, "kid": kid, "alg": "EdDSA"}))
    if signed_kid != kid:  # the key rotated between the two calls; sign again under the one named
        raise RuntimeError("the receipt key rotated while a receipt was being issued")
    return {"body": body, "ledger": ledger, "kid": kid, "alg": "EdDSA", "signature": signature}


@dataclass
class ReceiptCheck:
    valid: bool                      # signature good, body bound to the ledger link, data matches
    trusted: bool                    # and the signing key has not been revoked
    kid: str = ""
    key_status: str = ""
    problems: List[str] = field(default_factory=list)


def verify_receipt(receipt: Dict[str, Any], public_keys: List[Dict[str, Any]], *,
                   sent_rows: Optional[List[Dict[str, Any]]] = None,
                   rows: Optional[List[Dict[str, Any]]] = None,
                   quarantined_rows: Optional[List[Dict[str, Any]]] = None) -> ReceiptCheck:
    """Check a receipt against the key list and, when given, the data it claims to describe."""
    problems: List[str] = []
    try:
        body, ledger = receipt["body"], receipt["ledger"]
        kid, signature = receipt["kid"], receipt["signature"]
    except (KeyError, TypeError):
        return ReceiptCheck(False, False, problems=["the receipt is missing a body, ledger, kid or signature"])
    signed = canonical_bytes({"body": body, "ledger": ledger, "kid": kid, "alg": receipt.get("alg", "EdDSA")})
    signature_check = verify_signature(signed, kid, signature, public_keys)
    if not signature_check.trusted:
        problems.append(signature_check.reason)  # a bad signature, an unknown key or a revoked one
    bound = ledger.get("cert_hash") == sha256_of(body)
    if not bound:
        problems.append("the receipt body does not match the ledger record it names")
    data_matches = True
    for label, data, expected in (("sent rows", sent_rows, body.get("input_sha256")),
                                  ("returned rows", rows, body.get("rows_sha256")),
                                  ("quarantined rows", quarantined_rows, body.get("quarantined_sha256"))):
        if data is not None and rows_sha256(data) != expected:
            data_matches = False
            problems.append(f"the {label} are not the ones this receipt describes")
    valid = signature_check.valid and bound and data_matches
    return ReceiptCheck(valid=valid, trusted=valid and signature_check.trusted, kid=kid,
                        key_status=signature_check.key_status, problems=problems)
