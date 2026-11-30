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
                   quarantined_rows: Optional[List[Dict[str, Any]]] = None) -> ReceiptCheck:
    """Check a receipt against the key list and, when given, the data it claims to describe."""
    problems: List[str] = []
    try:
        body, ledger = receipt["body"], receipt["ledger"]
        kid, signature = receipt["kid"], receipt["signature"]
    except (KeyError, TypeError):
        return ReceiptCheck(False, False, problems=["the receipt is missing a body, ledger, kid or signature"])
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
    valid = sig_valid and bound and data_matches
    return ReceiptCheck(valid=valid, trusted=valid and sig_trusted, kid=kid, key_status=status, problems=problems)
