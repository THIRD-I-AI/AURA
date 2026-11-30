"""Drop-in batch healing: rows in, ``(clean, quarantined, repairs, alerts, receipt)`` out.

    clean, quarantined, repairs, alerts, receipt = uasr.heal("vendor_orders", df)

See ``UASRClient.heal``. This module holds the two pieces that do not need a connection: turning a
batch into the plain JSON rows that are sent (and fingerprinted), and the result object.
"""
from __future__ import annotations

import json
import math
from typing import Any, Dict, Iterator, List, Optional

from .receipt import ReceiptCheck

MODES = ("quarantine_only", "auto_heal_proven")


def _default(value: Any) -> Any:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "item"):  # numpy scalars
        return value.item()
    return str(value)


def _no_nan(obj: Any) -> Any:
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    if isinstance(obj, dict):
        return {k: _no_nan(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_no_nan(v) for v in obj]
    return obj


def to_rows(batch: Any) -> List[Dict[str, Any]]:
    """A list of dicts or a pandas DataFrame as the plain JSON rows that are sent and fingerprinted:
    NaN and infinities become null, numpy scalars become Python numbers, timestamps become ISO text."""
    if hasattr(batch, "astype") and hasattr(batch, "to_dict") and hasattr(batch, "columns"):
        records = batch.astype(object).where(batch.notna(), None).to_dict("records")
    elif isinstance(batch, (list, tuple)):
        records = list(batch)
    else:
        raise TypeError("pass a list of dicts or a pandas DataFrame")
    return json.loads(json.dumps(_no_nan(records), default=_default, ensure_ascii=False))


class HealResult:
    """What one batch came back as. Unpacks like a tuple:
    ``clean, quarantined, repairs, alerts, receipt = result``.

    ``repairs`` lists every proven repair with ``applied`` True (it changed the rows) or False (it is
    only proposed, as in ``quarantine_only`` mode). ``quarantined`` lists ``{index, row, reason}``: the
    row exactly as sent, its position in the batch, and why it was held back."""

    def __init__(self, raw: Dict[str, Any], sent_rows: List[Dict[str, Any]], client: Any = None,
                 baselined: bool = False) -> None:
        self.raw = raw
        self.sent_rows = sent_rows
        self.baselined = baselined
        self._client = client
        self.mode: str = raw.get("mode", "")
        self.status: str = raw.get("status", "")
        self.healed: bool = bool(raw.get("healed"))
        self.degraded: bool = bool(raw.get("degraded"))
        self.reason: Optional[str] = raw.get("reason")
        self.clean_rows: List[Dict[str, Any]] = raw.get("rows") or []
        self.quarantined_rows: List[Dict[str, Any]] = raw.get("quarantined_rows") or []
        self.repairs: List[Dict[str, Any]] = (
            [dict(r, applied=True) for r in raw.get("repairs") or []]
            + [dict(r, applied=False) for r in raw.get("proposed_repairs") or []])
        self.alerts: List[Dict[str, Any]] = raw.get("alerts") or []
        self.receipt: Optional[Dict[str, Any]] = raw.get("receipt")

    def _fields(self) -> tuple:
        return self.clean_rows, self.quarantined_rows, self.repairs, self.alerts, self.receipt

    def __iter__(self) -> Iterator[Any]:
        return iter(self._fields())

    def __getitem__(self, index: int) -> Any:
        return self._fields()[index]

    def __len__(self) -> int:
        return 5

    def verify(self) -> ReceiptCheck:
        """Check the receipt against the signing keys and this batch's data, offline."""
        from .client import ReceiptError

        if self.receipt is None:
            raise ReceiptError("this heal has no receipt")
        if self._client is None:
            raise ReceiptError("no client to fetch the signing keys with")
        return self._client._verify_receipt(self.receipt, self.sent_rows, self.clean_rows, self.quarantined_rows)

    def clean_df(self):
        import pandas as pd
        return pd.DataFrame(self.clean_rows)

    def quarantined_df(self):
        """The held rows as a DataFrame, with the position each had in the batch and why it was held."""
        import pandas as pd
        return pd.DataFrame([dict(q.get("row") or {}, _index=q.get("index"), _reason=q.get("reason"))
                             for q in self.quarantined_rows])

    def __repr__(self) -> str:
        return (f"HealResult(mode={self.mode!r}, clean={len(self.clean_rows)}, "
                f"quarantined={len(self.quarantined_rows)}, repairs={len(self.repairs)}, "
                f"alerts={len(self.alerts)}, receipt={'yes' if self.receipt else 'no'})")
