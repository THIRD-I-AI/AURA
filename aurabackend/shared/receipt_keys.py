"""Ed25519 keys for UASR receipts, with key ids and rotation.

A receipt says "UASR repaired / quarantined / rolled back these rows" and is worth only as much as
the key that signed it. So every key has an id (``kid``, taken from the public key), a receipt
names the kid that signed it, and the keyring keeps the public half of every key it ever issued,
with the dates it was current:

- ``rotate()`` issues a new key and retires the old one. Receipts the old key signed still verify
  (its public key is kept) and carry its dates.
- ``revoke(kid)`` is for a key that may have leaked: its receipts still check mathematically but
  are reported as untrusted, and a new key takes over if it was the current one.

These are NOT the audit-certificate key of ``counterfactual_service/signing.py``. That key lives
on a server whose files any signed-in user could read for two months (BUG-189), with no logs to
say whether anyone did, so nothing new is signed with it.

Storage, under ``AURA_RECEIPT_KEY_DIR`` (default ``<AURA_SIGNING_KEY_DIR or data/keys>/receipts``):
``keyring.json`` (public metadata, no secrets) and one ``receipt-<kid>.pem`` (0600) per key. The
keyring is re-read on every use, so a rotation made by ``python -m uasr.rotate_receipt_key`` in another
process is picked up at once. An unreadable keyring is an error, never a reason to start a new one:
that would orphan every key already issued.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

logger = logging.getLogger("aura.shared.receipt_keys")

ALG = "EdDSA"
_KEYRING_FILE = "keyring.json"


class KeyringError(RuntimeError):
    """The keyring cannot be read or written; nothing is signed rather than guessing."""


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64u(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def key_dir() -> Path:
    explicit = os.getenv("AURA_RECEIPT_KEY_DIR", "").strip()
    if explicit:
        return Path(explicit)
    base = os.getenv("AURA_SIGNING_KEY_DIR", "").strip() or "data/keys"
    return Path(base) / "receipts"


def _raw_public(private: "ed25519.Ed25519PrivateKey") -> bytes:
    return private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw)


def kid_of(raw_public: bytes) -> str:
    return hashlib.sha256(raw_public).hexdigest()[:16]


class Keyring:
    def __init__(self, directory: Optional[Path] = None) -> None:
        self._dir = Path(directory) if directory is not None else key_dir()
        self._lock = threading.Lock()
        self._private: Dict[str, "ed25519.Ed25519PrivateKey"] = {}

    @property
    def directory(self) -> Path:
        return self._dir

    # ── storage ────────────────────────────────────────────────────────

    def _read(self) -> List[Dict[str, Any]]:
        path = self._dir / _KEYRING_FILE
        if not path.exists():
            if any(self._dir.glob("receipt-*.pem")):
                # A deleted keyring beside key files that exist is not a new one: starting afresh would
                # leave the old keys unlisted, and every receipt they signed unverifiable.
                raise KeyringError(f"receipt keyring {path} is missing, but key files exist beside it; "
                                   "restore the keyring from a backup instead of starting a new one")
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            keys = data["keys"]
            if not isinstance(keys, list):
                raise TypeError("keys is not a list")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise KeyringError(f"receipt keyring {path} is unreadable: {exc}") from exc
        if not keys and any(self._dir.glob("receipt-*.pem")):
            # A file that lists no key beside key files that exist is a truncated keyring, not a new
            # one: starting afresh would orphan every key already issued.
            raise KeyringError(f"receipt keyring {path} lists no keys, but key files exist beside it; "
                               "restore the keyring from a backup instead of starting a new one")
        return keys

    def _write(self, keys: List[Dict[str, Any]]) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self._dir, prefix=".keyring.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "keys": keys}, fh, indent=2, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())  # a crash after the replace must not leave an empty keyring behind
            os.replace(tmp, self._dir / _KEYRING_FILE)
        except OSError as exc:
            raise KeyringError(f"cannot write the receipt keyring in {self._dir}: {exc}") from exc
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _issue(self, note: str) -> Tuple[Dict[str, Any], "ed25519.Ed25519PrivateKey"]:
        """A new key: its PEM is written (0600, never overwritten) and its entry returned."""
        private = ed25519.Ed25519PrivateKey.generate()
        raw = _raw_public(private)
        kid = kid_of(raw)
        pem = private.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        self._dir.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(self._dir / f"receipt-{kid}.pem", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(pem)
        except OSError as exc:
            raise KeyringError(f"cannot write a receipt key in {self._dir}: {exc}") from exc
        entry = {"kid": kid, "alg": ALG, "x": _b64u(raw), "status": "active",
                 "created_at": _now(), "retired_at": None, "revoked_at": None, "note": note}
        self._private[kid] = private
        return entry, private

    def _load_private(self, kid: str) -> "ed25519.Ed25519PrivateKey":
        if kid in self._private:
            return self._private[kid]
        path = self._dir / f"receipt-{kid}.pem"
        try:
            private = serialization.load_pem_private_key(path.read_bytes(), password=None)
        except (OSError, ValueError, TypeError) as exc:
            raise KeyringError(f"the private key for receipt key {kid} cannot be read: {exc}") from exc
        if not isinstance(private, ed25519.Ed25519PrivateKey) or kid_of(_raw_public(private)) != kid:
            raise KeyringError(f"{path} is not the Ed25519 key {kid}")
        self._private[kid] = private
        return private

    # ── use ────────────────────────────────────────────────────────────

    def current(self) -> Tuple[str, "ed25519.Ed25519PrivateKey"]:
        """The key that signs now, created on first use."""
        with self._lock:
            keys = self._read()
            active = [k for k in keys if k.get("status") == "active"]
            if not active:
                entry, private = self._issue("first key")
                self._write(keys + [entry])
                logger.warning("receipt keyring: issued the first signing key %s", entry["kid"])
                return entry["kid"], private
            if len(active) > 1:
                logger.error("receipt keyring has %d active keys; using the newest", len(active))
            newest = max(active, key=lambda k: k.get("created_at") or "")
            return newest["kid"], self._load_private(newest["kid"])

    def sign(self, payload: bytes) -> Tuple[str, str]:
        kid, private = self.current()
        return kid, _b64u(private.sign(payload))

    def rotate(self, note: str = "") -> str:
        """Issue a new key and retire the current one. Returns the new kid."""
        with self._lock:
            keys = self._read()
            entry, _ = self._issue(note or "rotation")
            now = _now()
            for key in keys:
                if key.get("status") == "active":
                    key["status"], key["retired_at"] = "retired", now
            self._write(keys + [entry])
            logger.warning("receipt keyring: rotated to %s", entry["kid"])
            return entry["kid"]

    def revoke(self, kid: str, reason: str = "") -> None:
        """Mark a key untrusted. If it was the current key, a new one takes over."""
        with self._lock:
            keys = self._read()
            target = next((k for k in keys if k.get("kid") == kid), None)
            if target is None:
                raise KeyringError(f"no receipt key {kid}")
            was_active = target.get("status") == "active"
            target["status"], target["revoked_at"] = "revoked", _now()
            target["note"] = (target.get("note") or "") + (f" | revoked: {reason}" if reason else " | revoked")
            if was_active:
                keys.append(self._issue(f"replaces revoked {kid}")[0])
            self._write(keys)
            logger.warning("receipt keyring: revoked %s", kid)

    def public_keys(self) -> List[Dict[str, Any]]:
        """Every key ever issued, public half only (JWKS-shaped, plus its dates and status)."""
        with self._lock:
            return [{
                "kty": "OKP", "crv": "Ed25519", "alg": ALG, "kid": k["kid"], "x": k["x"],
                "status": k.get("status"), "created_at": k.get("created_at"),
                "retired_at": k.get("retired_at"), "revoked_at": k.get("revoked_at"),
            } for k in self._read()]


@dataclass(frozen=True)
class Verification:
    valid: bool      # the signature is mathematically correct for the named key
    trusted: bool    # and that key has not been revoked
    reason: str
    kid: str
    key_status: str


def verify(payload: bytes, kid: str, signature: str, public_keys: List[Dict[str, Any]]) -> Verification:
    """Check ``signature`` over ``payload`` against the key ``kid`` in ``public_keys``."""
    key = next((k for k in public_keys if k.get("kid") == kid), None)
    if key is None:
        return Verification(False, False, f"no key {kid} in the key list", kid, "unknown")
    status = str(key.get("status") or "unknown")
    try:
        public = ed25519.Ed25519PublicKey.from_public_bytes(_unb64u(key["x"]))
        public.verify(_unb64u(signature), payload)
    except (InvalidSignature, ValueError, KeyError, TypeError):
        return Verification(False, False, "the signature does not match", kid, status)
    if status == "revoked":
        return Verification(True, False, f"signed by key {kid}, which has been revoked", kid, status)
    return Verification(True, True, "ok", kid, status)


_default: Optional[Keyring] = None
_default_lock = threading.Lock()


def default_keyring() -> Keyring:
    global _default
    with _default_lock:
        if _default is None or _default._dir != key_dir():
            _default = Keyring()
        return _default
