"""Offline verification of a UASR receipt.

Needs the `cryptography` package and nothing from the AURA server code. A receipt is trusted only
as far as the key list it is checked against: fetch the list once, keep it
(``UASRClient.save_public_keys``) and pass it back in (``UASRClient(pinned_keys=...)``) if you do not
want to take the key list from the same server that issued the receipt.

The canonical form and the row fingerprint are the ones the server uses (``uasr/receipts.py``); a test
in the AURA repository checks that the two agree byte for byte.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional

_ALG = "EdDSA"


def _finite(obj: Any) -> Any:
    if isinstance(obj, float) and not math.isfinite(obj):
        return "NaN" if math.isnan(obj) else ("Infinity" if obj > 0 else "-Infinity")
    if isinstance(obj, dict):
        return {k: _finite(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_finite(v) for v in obj]
    return obj


def canonical_bytes(obj: Any) -> bytes:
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
    digest = hashlib.sha256()
    for row in rows:
        digest.update(canonical_bytes(row))
        digest.update(b"\n")
    return "sha256:" + digest.hexdigest()


def _digest(obj: Any, salt: str = "") -> str:
    return sha256_of({"salt": salt, "value": obj} if salt else obj)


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
    """What a heal response says about itself, in the form the receipt records it (the server's
    ``uasr/receipts.py::claims_of``). A receipt holds counts, names and digests, never a cell value, so
    the repairs, alerts and hold reasons in a response are checked against it by recomputing the digests. The
    digests of the texts a receipt must not carry are salted with the response's ``receipt_salt``, which the
    service returns beside the receipt and never inside it."""
    rows = response.get("rows") or []
    held = response.get("quarantined_rows") or []
    applied = response.get("repairs") or []
    changing = [r for r in applied if r.get("type") != "new_column"]
    reasons: Dict[str, int] = {}
    for q in held:
        reason = str(q.get("reason", ""))
        reasons[reason] = reasons.get(reason, 0) + 1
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


@dataclass
class ReceiptCheck:
    valid: bool                      # signature good, body bound to its ledger link, data matches
    trusted: bool                    # and the signing key has not been revoked
    kid: str = ""
    key_status: str = ""
    problems: List[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return self.trusted


def _unb64u(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _check_signature(payload: bytes, kid: str, signature: str, public_keys: List[Dict[str, Any]]):
    """(valid, trusted, key_status, reason)"""
    key = next((k for k in public_keys if k.get("kid") == kid), None)
    if key is None:
        return False, False, "unknown", f"no key {kid} in the key list"
    status = str(key.get("status") or "unknown")
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric import ed25519
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("verifying a receipt needs the `cryptography` package: pip install cryptography") from exc
    try:
        ed25519.Ed25519PublicKey.from_public_bytes(_unb64u(key["x"])).verify(_unb64u(signature), payload)
    except (InvalidSignature, ValueError, KeyError, TypeError):
        return False, False, status, "the signature does not match"
    if status == "revoked":
        return True, False, status, f"signed by key {kid}, which has been revoked"
    return True, True, status, "ok"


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
    signed = canonical_bytes({"body": body, "ledger": ledger, "kid": kid, "alg": receipt.get("alg", _ALG)})
    sig_valid, sig_trusted, status, reason = _check_signature(signed, kid, signature, public_keys)
    if not sig_trusted:
        problems.append(reason)  # a bad signature, an unknown key or a revoked one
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
    valid = sig_valid and bound and data_matches
    return ReceiptCheck(valid=valid, trusted=valid and sig_trusted, kid=kid, key_status=status, problems=problems)
