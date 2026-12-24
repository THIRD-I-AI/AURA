"""Signed receipts: cryptographic proof of what UASR did to one batch.

A receipt binds, with an Ed25519 signature and a record in the tenant's hash-chained audit ledger
(``shared/audit_ledger``):

- fingerprints of the rows exactly as SENT, the rows RETURNED and the rows QUARANTINED, so anyone
  holding the data can check that the receipt describes it and nothing else;
- the repairs that were applied, and the ones that were only proposed, each with the digest of the proof
  the batch itself supplied;
- for a repair no batch can prove (``repair_proposals``), the id of the proposal whose approval it ran under,
  or that waits for one: the decision itself, and who made it, is a record of its own in the same ledger,
  under that id;
- a digest of why each group of held rows was held, and of each alert (``claims_of``);
- the canary's decisions: repairs it opened a watch on, kept, or rolled back.

It contains no cell value: counts, names of columns and rules, and SHA-256 digests only. (A digest of
a row with little entropy can be confirmed by someone who guesses the row, so a receipt is for the
parties who may already see the data.) Verification needs only the signing key list
(``GET /uasr/receipts/keys``) and, to tie a receipt to data, the response and the rows themselves.
``cert_hash`` in the ledger record is the hash of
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

from fastapi.encoders import jsonable_encoder

from shared import audit_ledger
from shared.receipt_keys import Keyring, default_keyring
from shared.receipt_keys import verify as verify_signature

RECEIPT_VERSION = 1
KIND = "uasr.heal"
# A heal stops waiting for the audit ledger after about this long: a locked or unreachable ledger would
# otherwise hold every heal of the tenant for minutes (SQLite's busy timeout, times the retries) while the
# caller's own request times out. Cancelling a write that waits inside SQLite takes up to its own busy
# timeout (5 s) longer, so a heal returns within roughly 5 to 13 seconds. The rows are the caller's
# whatever happens here (service._attach_receipt).
LEDGER_TIMEOUT_SECONDS = 5.0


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


def _digest(obj: Any, salt: str = "") -> str:
    """The digest of ``obj`` as the caller receives it: after the service's JSON encoding and a trip through
    JSON text (a dict key is text there, whatever it was), and salted when a ``salt`` is given."""
    seen = json.loads(json.dumps(jsonable_encoder(obj)))
    return sha256_of({"salt": salt, "value": seen} if salt else seen)


def _repairs(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [{"type": r.get("type"), "column": r.get("column"),
             "proof_sha256": _digest(r.get("proof") or {})} for r in items or []]


def _proposals(response: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Where a person comes into this heal: the proposal whose approval each applied repair ran under, and the one each
    repair that was not applied waits on, with the status it had.

    A list of its own, not fields of the repairs: a client from before proposals recomputes the repairs whole, and would
    reject a receipt that says more about them. It does not look at a key it does not know."""
    out = []
    for r in response.get("repairs") or []:
        proof = r.get("proof")
        approval = proof.get("approval") if isinstance(proof, dict) else None
        if isinstance(approval, dict) and approval.get("proposal_id"):
            out.append({"proposal_id": approval["proposal_id"], "type": r.get("type"), "column": r.get("column"),
                        "status": "approved", "applied": True})
    for r in response.get("proposed_repairs") or []:
        if r.get("proposal_id"):
            out.append({"proposal_id": r["proposal_id"], "type": r.get("type"), "column": r.get("column"),
                        "status": r.get("status"), "applied": False})
    return out


def _alerts(items: List[Dict[str, Any]], salt: str) -> List[Dict[str, Any]]:
    return [{"type": a.get("type"), "sha256": _digest(a, salt)} for a in items or []]


def _watches(items: List[Dict[str, Any]], salt: str) -> List[Dict[str, Any]]:
    keep = ("type", "column", "param", "status")
    return [{**{k: w.get(k) for k in keep}, "reason_sha256": _digest(w.get("reason"), salt)} for w in items or []]


def claims_of(response: Dict[str, Any]) -> Dict[str, Any]:
    """What a heal response says about itself, in the form the receipt records it.

    No cell value is copied into a receipt. A hold reason quotes the cell that failed it ("value
    'SSN-123-45-6789' does not cast losslessly back to int"), and an alert can quote the repeated key it
    found, so every free-text field is recorded as a digest and the reader who holds the response
    recomputes it. The SDK's ``verify_receipt`` does that with the same function (``uasr_client/receipt.py``);
    a receipt that does not describe the response it came with does not verify.

    Those digests are salted with ``response["receipt_salt"]``, which the service draws for each heal and
    returns in the response, never in the receipt: a reason is a public sentence around one cell, so an
    unsalted digest of it can be guessed out of a receipt that travels without its response."""
    rows = response.get("rows") or []
    held = response.get("quarantined_rows") or []
    applied = response.get("repairs") or []
    # A kept new column is listed among the repairs but changes no value of any row.
    changing = [r for r in applied if r.get("type") != "new_column"]
    reasons = Counter(str(q.get("reason", "")) for q in held)
    canary = response.get("canary") or {}
    salt = str(response.get("receipt_salt") or "")
    return {
        "outcome": {
            "status": response.get("status"), "healed": bool(response.get("healed")),
            "degraded": bool(response.get("degraded")),
            "drift_detected": bool(response.get("drift_detected")),
            "drift_type": response.get("drift_type"),
        },
        "counts": {
            "clean": 0 if changing else len(rows),
            "repaired": len(rows) if changing else 0,
            "quarantined": len(held),
        },
        "repairs": _repairs(applied),
        "proposed_repairs": _repairs(response.get("proposed_repairs")),
        "proposals": _proposals(response),
        "quarantine_reasons": sorted(({"reason_sha256": _digest(r, salt), "count": n} for r, n in reasons.items()),
                                     key=lambda d: d["reason_sha256"]),
        "alerts": _alerts(response.get("alerts"), salt),
        "canary": {name: _watches(canary.get(name), salt) for name in ("opened", "kept", "rolled_back")},
    }


def claim_problems(body: Dict[str, Any], response: Dict[str, Any], *, source_id: Optional[str] = None,
                   mode: Optional[str] = None, sent_count: Optional[int] = None,
                   batch_id: Optional[str] = None) -> List[str]:
    """The ways a receipt body differs from what the response it came with says about itself.
    ``batch_id`` is the id the caller sent, when it sent one: a receipt (or a whole response) replayed from an
    earlier call names another batch."""
    expected = claims_of(response)
    body = {"proposals": [], **body}  # a receipt from before proposals names none
    if sent_count is not None:
        expected["counts"] = {"sent": sent_count, **expected["counts"]}
    elif isinstance(body.get("counts"), dict):
        body = {**body, "counts": {k: v for k, v in body["counts"].items() if k != "sent"}}
    for key, value in (("source_id", source_id), ("mode", mode), ("batch_id", batch_id or response.get("batch_id"))):
        if value is not None:
            expected[key] = value
    return [f"the receipt's {key} is not what the response says" for key, value in expected.items()
            if body.get(key) != value]


def build_body(*, tenant_id: str, source_id: str, batch_id: str, mode: str, sent_count: int,
               sent_sha256: str, rows_digest: str, quarantined_digest: str,
               response: Dict[str, Any]) -> Dict[str, Any]:
    claims = claims_of(response)
    return {
        "v": RECEIPT_VERSION,
        "kind": KIND,
        "receipt_id": "uasr_" + uuid.uuid4().hex[:20],
        "issued_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tenant_id": tenant_id,
        "source_id": source_id,
        "batch_id": batch_id,
        "mode": mode,
        "input_sha256": sent_sha256,
        "rows_sha256": rows_digest,
        "quarantined_sha256": quarantined_digest,
        **claims,
        "counts": {"sent": sent_count, **claims["counts"]},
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
    approvals = sorted({p["proposal_id"] for p in body["proposals"] if p["applied"]})
    record = await asyncio.wait_for(audit_ledger.append_audit_with_retry(
        tenant_id=tenant_id, kind=KIND, subject_id=source_id, subject_type="uasr_source",
        preparer_id="uasr", cert_hash=body_hash, input_fingerprint=body["input_sha256"],
        payload={"receipt_id": body["receipt_id"], "batch_id": batch_id, "mode": mode,
                 "counts": body["counts"], "kid": kid, **({"approvals": approvals} if approvals else {})},
    ), LEDGER_TIMEOUT_SECONDS)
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
                   quarantined_rows: Optional[List[Dict[str, Any]]] = None,
                   response: Optional[Dict[str, Any]] = None, source_id: Optional[str] = None,
                   mode: Optional[str] = None, batch_id: Optional[str] = None) -> ReceiptCheck:
    """Check a receipt against the key list and, when given, the data it claims to describe and the
    response (repairs, alerts, hold reasons, counts) it came with."""
    problems: List[str] = []
    try:
        body, ledger = receipt["body"], receipt["ledger"]
        kid, signature = receipt["kid"], receipt["signature"]
    except (KeyError, TypeError):
        return ReceiptCheck(False, False, problems=["the receipt is missing a body, ledger, kid or signature"])
    if not (isinstance(body, dict) and isinstance(ledger, dict) and isinstance(kid, str) and isinstance(signature, str)):
        return ReceiptCheck(False, False, problems=["the receipt is malformed"])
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
    if response is not None:
        for problem in claim_problems(body, response, source_id=source_id, mode=mode, batch_id=batch_id,
                                      sent_count=None if sent_rows is None else len(sent_rows)):
            data_matches = False
            problems.append(problem)
    valid = signature_check.valid and bound and data_matches
    return ReceiptCheck(valid=valid, trusted=valid and signature_check.trusted, kid=kid,
                        key_status=signature_check.key_status, problems=problems)
