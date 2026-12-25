"""
Sync + async HTTP clients for the UASR self-healing API.

    from uasr_client import UASRClient

    with UASRClient("http://localhost:8000") as uasr:
        uasr.register_baseline("orders", rows=history)
        result = uasr.ingest("orders", rows=new_batch)
        if result.drift_detected:
            print(result.severity, result.shim_deployed)

Both a blocking :class:`UASRClient` and an :class:`AsyncUASRClient` are
provided; they share request/response handling via a small mixin.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

import httpx

from .heal import MODES, HealResult, columns_of, to_rows
from .models import (
    BaselineResult,
    DeploymentInfo,
    GateResult,
    IngestResult,
    MetricsSnapshot,
    SourceInfo,
)
from .receipt import ReceiptCheck, verify_receipt

DEFAULT_TIMEOUT = 30.0
KEY_CACHE_SECONDS = 300.0  # how long a fetched key list is trusted: a revocation is seen within this
_USER_AGENT = "uasr-client/0.1.0"


# ─────────────────────────────────────────────────────────────────────
# Exceptions
# ─────────────────────────────────────────────────────────────────────
class UASRError(Exception):
    """Base class for all client errors."""


class UASRConnectionError(UASRError):
    """The service could not be reached."""


class ReceiptError(UASRError):
    """A heal's receipt is missing, does not match the data, or is not trusted.

    ``result`` is the heal as the service returned it, unverified: the batch was already processed
    there, so retrying heals it a second time."""

    def __init__(self, message: str, result: Optional[HealResult] = None):
        super().__init__(message)
        self.result = result


class UASRAPIError(UASRError):
    """The service returned a non-2xx response."""

    def __init__(self, status_code: int, detail: Any, url: str = ""):
        self.status_code = status_code
        self.detail = detail
        self.url = url
        super().__init__(f"HTTP {status_code} from {url}: {detail}")


# ─────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────
def _rows_to_payload(
    rows: Sequence[Dict[str, Any]],
    columns: Optional[Sequence[str]],
) -> Dict[str, Any]:
    """Normalise a list-of-dict batch into the service's columns/rows shape.

    If ``columns`` is not given, they are inferred from the first row.
    """
    rows = list(rows)
    if columns is None:
        columns = list(rows[0].keys()) if rows else []
    return {"columns": list(columns), "rows": rows}


def _raise_for_status(resp: httpx.Response) -> None:
    if resp.is_success:
        return
    try:
        detail = resp.json()
        detail = detail.get("detail", detail) if isinstance(detail, dict) else detail
    except Exception:
        detail = resp.text
    raise UASRAPIError(resp.status_code, detail, str(resp.url))


# ─────────────────────────────────────────────────────────────────────
# Sync client
# ─────────────────────────────────────────────────────────────────────
class UASRClient:
    """Blocking client for the UASR self-healing service."""

    def __init__(
        self,
        base_url: str = "http://localhost:8000",
        *,
        timeout: float = DEFAULT_TIMEOUT,
        api_key: Optional[str] = None,
        transport: Optional[httpx.BaseTransport] = None,
        mode: str = "quarantine_only",
        verify_receipts: bool = True,
        pinned_keys: Union[None, List[Dict[str, Any]], str, Path] = None,
    ):
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        headers = {"User-Agent": _USER_AGENT}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            headers=headers,
            transport=transport,
        )
        self.mode = mode
        self.verify_receipts = verify_receipts
        self._pinned = pinned_keys is not None
        self._keys: Optional[List[Dict[str, Any]]] = self._load_keys(pinned_keys) if self._pinned else None
        self._keys_at = time.monotonic()
        self._seeded: set = set()

    # -- lifecycle ----------------------------------------------------
    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "UASRClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- internal -----------------------------------------------------
    def _request(self, method: str, path: str, **kw: Any) -> Any:
        try:
            resp = self._http.request(method, path, **kw)
        except httpx.ConnectError as e:
            raise UASRConnectionError(f"cannot reach UASR at {self._http.base_url}: {e}") from e
        _raise_for_status(resp)
        return resp.json() if resp.content else {}

    # -- API ----------------------------------------------------------
    def deployment(self) -> DeploymentInfo:
        return DeploymentInfo.model_validate(self._request("GET", "/uasr/deployment"))

    def register_baseline(
        self,
        source_id: str,
        rows: Sequence[Dict[str, Any]],
        *,
        columns: Optional[Sequence[str]] = None,
        schema_snapshot: Optional[Dict[str, Any]] = None,
    ) -> BaselineResult:
        """Make ``rows`` the reference for ``source_id``, replacing the baseline it has. An approval people gave for the
        source was given for that baseline, so another one ends it (``approvals_ended`` counts them): the next batch
        that needs the repair is held and proposed again."""
        body = {"source_id": source_id, **_rows_to_payload(rows, columns)}
        if schema_snapshot is not None:
            body["schema_snapshot"] = schema_snapshot
        return BaselineResult.model_validate(self._request("POST", "/uasr/baseline", json=body))

    def ingest(
        self,
        source_id: str,
        rows: Sequence[Dict[str, Any]],
        *,
        batch_id: str = "",
        columns: Optional[Sequence[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> IngestResult:
        body = {"source_id": source_id, "batch_id": batch_id, **_rows_to_payload(rows, columns)}
        if metadata:
            body["metadata"] = metadata
        return IngestResult.model_validate(self._request("POST", "/uasr/ingest", json=body))

    # -- drop-in healing ------------------------------------------------
    def baseline(
        self,
        source_id: str,
        batch: Any,
        *,
        replace: bool = False,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Register ``batch`` (a list of dicts or a DataFrame) as the reference for ``source_id``. An
        existing baseline is kept unless ``replace=True``: replacing it makes today's drift the new normal, and
        ends the approvals people gave for the source (``approvals_ended``), which were for the baseline it had.
        The same rows registered again are the same baseline, and end nothing."""
        rows = to_rows(batch)
        out = self._request("POST", "/uasr/baseline", json={
            "source_id": source_id, "columns": columns_of(rows), "rows": rows, "only_if_absent": not replace,
            "metadata": metadata or {}})
        self._seeded.add(source_id)
        return out

    def heal(
        self,
        source_id: str,
        batch: Any,
        *,
        mode: Optional[str] = None,
        batch_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> HealResult:
        """Send one batch through UASR and get back ``(clean, quarantined, repairs, alerts, receipt)``.

        The first batch you send for a source becomes its baseline (the reference every later batch is
        compared against): send a known-good batch first, or call ``baseline`` yourself.

        ``mode="quarantine_only"`` (the default) changes nothing you sent: rows come back as sent, rows a
        *proven* repair would have touched are held back with that reason, and the repair is returned as
        a proposal (``applied`` False). ``mode="auto_heal_proven"`` applies the repairs the batch itself
        proves (a rename, a lossless retype, a unit change) behind a canary that rolls them back if later
        batches contradict them; rows nothing proves are still held back, never guessed.

        Every heal comes back with a signed receipt. By default it is verified before this returns, and
        ``ReceiptError`` is raised if it is missing, does not match the data, or is not trusted."""
        mode = mode or self.mode
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        rows = to_rows(batch)
        if not rows:
            return HealResult({"status": "empty", "mode": mode, "healed": True, "rows": [],
                               "quarantined_rows": [], "repairs": [], "alerts": []}, rows, self)
        baselined = False
        if source_id not in self._seeded:
            baselined = self.baseline(source_id, rows, metadata=metadata).get("status") == "registered"
        raw = self._request("POST", "/uasr/heal", json={
            "source_id": source_id, **({"batch_id": batch_id} if batch_id else {}),
            "columns": columns_of(rows), "rows": rows, "mode": mode, "metadata": metadata or {}})
        if mode == "quarantine_only" and raw.get("mode") != mode:
            # An older service ignores the field and would apply repairs: never let that pass silently.
            raise UASRError("the service did not confirm mode=quarantine_only (it may be too old to support "
                            "it), so nothing it returned can be trusted to be unchanged")
        result = HealResult(raw, rows, self, baselined=baselined, source_id=source_id, batch_id=batch_id or "")
        if mode == "quarantine_only":
            changed = result.changed_rows()
            if changed:
                raise UASRError("quarantine_only returned rows that are not the rows sent (" + "; ".join(changed)
                                + "), so nothing it returned can be trusted to be unchanged")
        if self.verify_receipts:
            if result.receipt is None:
                raise ReceiptError("the service returned no receipt"
                                   + (f": {raw['receipt_error']}" if raw.get("receipt_error") else ""), result)
            try:
                check = result.verify()
            except UASRError as exc:  # the key list could not be fetched: the batch was healed all the same
                raise ReceiptError(f"the receipt could not be verified: {exc}", result) from exc
            if not check.trusted:
                raise ReceiptError("the receipt is not trusted: " + "; ".join(check.problems), result)
        return result

    # -- receipts ---------------------------------------------------------
    @staticmethod
    def _load_keys(keys: Union[List[Dict[str, Any]], str, Path]) -> List[Dict[str, Any]]:
        if isinstance(keys, (str, Path)):
            keys = json.loads(Path(keys).read_text(encoding="utf-8"))
        return keys["keys"] if isinstance(keys, dict) else list(keys)

    def public_keys(self, refresh: bool = False) -> List[Dict[str, Any]]:
        """The keys receipts are signed with, each with its dates and status. Fetched from the service
        unless you passed ``pinned_keys=`` (a list, or the path of a file ``save_public_keys`` wrote). A
        fetched list is kept for ``KEY_CACHE_SECONDS``, so a key revoked on the service stops being
        trusted by a long-lived client within that time."""
        stale = time.monotonic() - self._keys_at > KEY_CACHE_SECONDS
        if self._keys is None or ((refresh or stale) and not self._pinned):
            self._keys = self._request("GET", "/uasr/receipts/keys").get("keys", [])
            self._keys_at = time.monotonic()
        return self._keys

    def save_public_keys(self, path: Union[str, Path]) -> None:
        """Keep today's key list, so later receipts can be checked without trusting the service's list."""
        Path(path).write_text(json.dumps({"keys": self.public_keys(refresh=True)}, indent=2), encoding="utf-8")

    def _verify_receipt(self, receipt: Dict[str, Any], sent: List[Dict[str, Any]], rows: List[Dict[str, Any]],
                        held: List[Dict[str, Any]], **claims: Any) -> ReceiptCheck:
        check = verify_receipt(receipt, self.public_keys(), sent_rows=sent, rows=rows, quarantined_rows=held,
                               **claims)
        if not check.valid and any("no key" in p for p in check.problems) and not self._pinned:
            check = verify_receipt(receipt, self.public_keys(refresh=True), sent_rows=sent, rows=rows,
                                   quarantined_rows=held, **claims)  # the key may have been rotated in since we looked
        return check

    def gate_check(
        self,
        source_id: str,
        rows: Sequence[Dict[str, Any]],
        *,
        batch_id: str = "",
        columns: Optional[Sequence[str]] = None,
    ) -> GateResult:
        body = {"source_id": source_id, "batch_id": batch_id, **_rows_to_payload(rows, columns)}
        return GateResult.model_validate(self._request("POST", "/uasr/gate/check", json=body))

    def drift_status(self, source_id: Optional[str] = None, *, limit: int = 50) -> Dict[str, Any]:
        params: Dict[str, Any] = {"limit": limit}
        if source_id:
            params["source_id"] = source_id
        return self._request("GET", "/uasr/drift/status", params=params)

    def metrics(self, *, window_seconds: Optional[float] = None) -> MetricsSnapshot:
        params = {"window_seconds": window_seconds} if window_seconds is not None else None
        return MetricsSnapshot.model_validate(self._request("GET", "/uasr/metrics", params=params))

    def alerts(self, *, hu_floor: float = 0.3, resolution_floor: float = 0.5) -> Any:
        return self._request(
            "GET", "/uasr/metrics/alerts",
            params={"hu_floor": hu_floor, "resolution_floor": resolution_floor},
        )

    def sources(self) -> List[SourceInfo]:
        data = self._request("GET", "/uasr/sources")
        items = data.get("sources", data) if isinstance(data, dict) else data
        return [SourceInfo.model_validate(s) for s in items]

    def pending_approvals(self, *, limit: int = 50) -> Any:
        return self._request("GET", "/uasr/recovery/pending", params={"limit": limit})

    def approve(self, recovery_id: str, *, approver: str, note: Optional[str] = None) -> Any:
        body = {"approver": approver, "note": note}
        return self._request("POST", f"/uasr/recovery/{recovery_id}/approve", json=body)

    def reject(self, recovery_id: str, *, approver: str, reason: str) -> Any:
        body = {"approver": approver, "reason": reason}
        return self._request("POST", f"/uasr/recovery/{recovery_id}/reject", json=body)

    # Proposals: repairs a batch supports but cannot prove (a unit change in integer cents, for one), held and
    # filed once per source for a person to decide on. Approving one authorizes that repair for that source; every
    # heal still proves it on its own batch (ADR-002 phase 2c).

    def proposals(self, *, status: str = "pending", source_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        """The proposed repairs, newest first. ``status`` is pending, approved, rejected, revoked, expired (an approval
        that ended and that no batch has needed since) or all. ``approval_ended`` says why an approval no longer holds
        (``lapsed`` or ``new_baseline``), and a ``warning`` is something to check before you approve."""
        params: Dict[str, Any] = {"status": status, "limit": limit}
        if source_id:
            params["source_id"] = source_id
        return self._request("GET", "/uasr/proposals", params=params)["proposals"]

    def approve_proposal(
        self, proposal_id: str, *, approver: str, note: Optional[str] = None, expires_in_days: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Authorize the repair for its source: from the next batch on it is applied whenever the batch proves it.

        You vouch that the feed is in this unit and this currency, which no batch can check, so the approval lapses:
        after ``expires_in_days`` (1 to 365; the service's default, 90, when omitted) the repair is held and proposed
        again until it is approved once more. A new baseline ends it too. One that is in force is not approved a second
        time: to change how long it lasts, revoke it and approve it again.

        A 503 that says the approval is saved means that the audit ledger has not recorded it: it is not in force yet,
        and takes effect by itself once the ledger has it. Approving again does no harm."""
        body: Dict[str, Any] = {"approver": approver, "note": note}
        if expires_in_days is not None:
            body["expires_in_days"] = expires_in_days
        return self._request("POST", f"/uasr/proposals/{proposal_id}/approve", json=body)["proposal"]

    def reject_proposal(self, proposal_id: str, *, approver: str, reason: str) -> Dict[str, Any]:
        body = {"approver": approver, "reason": reason}
        return self._request("POST", f"/uasr/proposals/{proposal_id}/reject", json=body)["proposal"]

    def revoke_proposal(self, proposal_id: str, *, approver: str, reason: str) -> Dict[str, Any]:
        """End an approval: from the next batch on the repair is held, and stays held until someone approves it again."""
        body = {"approver": approver, "reason": reason}
        return self._request("POST", f"/uasr/proposals/{proposal_id}/revoke", json=body)["proposal"]

    def rollback(self, source_id: str) -> Any:
        return self._request("POST", "/uasr/rollback", json={"source_id": source_id})

    def mapek_status(self) -> Any:
        return self._request("GET", "/uasr/mapek/status")


# ─────────────────────────────────────────────────────────────────────
# Async client
# ─────────────────────────────────────────────────────────────────────
class AsyncUASRClient:
    """Async client for the UASR self-healing service (same surface)."""

    def __init__(
        self,
        base_url: str = "http://localhost:8000",
        *,
        timeout: float = DEFAULT_TIMEOUT,
        api_key: Optional[str] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        headers = {"User-Agent": _USER_AGENT}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            headers=headers,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "AsyncUASRClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()

    async def _request(self, method: str, path: str, **kw: Any) -> Any:
        try:
            resp = await self._http.request(method, path, **kw)
        except httpx.ConnectError as e:
            raise UASRConnectionError(f"cannot reach UASR at {self._http.base_url}: {e}") from e
        _raise_for_status(resp)
        return resp.json() if resp.content else {}

    async def deployment(self) -> DeploymentInfo:
        return DeploymentInfo.model_validate(await self._request("GET", "/uasr/deployment"))

    async def register_baseline(
        self,
        source_id: str,
        rows: Sequence[Dict[str, Any]],
        *,
        columns: Optional[Sequence[str]] = None,
        schema_snapshot: Optional[Dict[str, Any]] = None,
    ) -> BaselineResult:
        """See ``UASRClient.register_baseline``: it replaces the baseline and ends the approvals given for it."""
        body = {"source_id": source_id, **_rows_to_payload(rows, columns)}
        if schema_snapshot is not None:
            body["schema_snapshot"] = schema_snapshot
        return BaselineResult.model_validate(await self._request("POST", "/uasr/baseline", json=body))

    async def ingest(
        self,
        source_id: str,
        rows: Sequence[Dict[str, Any]],
        *,
        batch_id: str = "",
        columns: Optional[Sequence[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> IngestResult:
        body = {"source_id": source_id, "batch_id": batch_id, **_rows_to_payload(rows, columns)}
        if metadata:
            body["metadata"] = metadata
        return IngestResult.model_validate(await self._request("POST", "/uasr/ingest", json=body))

    async def gate_check(
        self,
        source_id: str,
        rows: Sequence[Dict[str, Any]],
        *,
        batch_id: str = "",
        columns: Optional[Sequence[str]] = None,
    ) -> GateResult:
        body = {"source_id": source_id, "batch_id": batch_id, **_rows_to_payload(rows, columns)}
        return GateResult.model_validate(await self._request("POST", "/uasr/gate/check", json=body))

    async def drift_status(self, source_id: Optional[str] = None, *, limit: int = 50) -> Dict[str, Any]:
        params: Dict[str, Any] = {"limit": limit}
        if source_id:
            params["source_id"] = source_id
        return await self._request("GET", "/uasr/drift/status", params=params)

    async def metrics(self, *, window_seconds: Optional[float] = None) -> MetricsSnapshot:
        params = {"window_seconds": window_seconds} if window_seconds is not None else None
        return MetricsSnapshot.model_validate(await self._request("GET", "/uasr/metrics", params=params))

    async def sources(self) -> List[SourceInfo]:
        data = await self._request("GET", "/uasr/sources")
        items = data.get("sources", data) if isinstance(data, dict) else data
        return [SourceInfo.model_validate(s) for s in items]

    async def approve(self, recovery_id: str, *, approver: str, note: Optional[str] = None) -> Any:
        body = {"approver": approver, "note": note}
        return await self._request("POST", f"/uasr/recovery/{recovery_id}/approve", json=body)

    async def reject(self, recovery_id: str, *, approver: str, reason: str) -> Any:
        body = {"approver": approver, "reason": reason}
        return await self._request("POST", f"/uasr/recovery/{recovery_id}/reject", json=body)

    async def proposals(
        self, *, status: str = "pending", source_id: Optional[str] = None, limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """The proposed repairs, newest first (see ``UASRClient.proposals``)."""
        params: Dict[str, Any] = {"status": status, "limit": limit}
        if source_id:
            params["source_id"] = source_id
        return (await self._request("GET", "/uasr/proposals", params=params))["proposals"]

    async def approve_proposal(
        self, proposal_id: str, *, approver: str, note: Optional[str] = None, expires_in_days: Optional[int] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"approver": approver, "note": note}
        if expires_in_days is not None:
            body["expires_in_days"] = expires_in_days
        return (await self._request("POST", f"/uasr/proposals/{proposal_id}/approve", json=body))["proposal"]

    async def reject_proposal(self, proposal_id: str, *, approver: str, reason: str) -> Dict[str, Any]:
        body = {"approver": approver, "reason": reason}
        return (await self._request("POST", f"/uasr/proposals/{proposal_id}/reject", json=body))["proposal"]

    async def revoke_proposal(self, proposal_id: str, *, approver: str, reason: str) -> Dict[str, Any]:
        body = {"approver": approver, "reason": reason}
        return (await self._request("POST", f"/uasr/proposals/{proposal_id}/revoke", json=body))["proposal"]

    async def rollback(self, source_id: str) -> Any:
        return await self._request("POST", "/uasr/rollback", json={"source_id": source_id})
