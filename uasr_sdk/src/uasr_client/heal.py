"""Drop-in batch healing: rows in, ``(clean, quarantined, repairs, alerts, receipt)`` out.

    clean, quarantined, repairs, alerts, receipt = uasr.heal("vendor_orders", df)

See ``UASRClient.heal``. This module holds the two pieces that do not need a connection: turning a
batch into the plain JSON rows that are sent (and fingerprinted), and the result object.
"""
from __future__ import annotations

import math
from decimal import Decimal
from typing import Any, Dict, Iterator, List, Optional

from .receipt import ReceiptCheck, canonical_bytes

MODES = ("quarantine_only", "auto_heal_proven")


def _key(key: Any) -> str:
    """A dict key as JSON text writes it."""
    return "true" if key is True else "false" if key is False else "null" if key is None else str(key)


def _plain(value: Any) -> Any:
    """``value`` as plain JSON. NaN, infinities and pandas' missing markers become null, numpy scalars
    become Python numbers, a Decimal a float, a timestamp ISO text; anything else its ``str``."""
    kind = type(value)
    if value is None or kind is str or kind is int or kind is bool:
        return value
    if kind is float:
        return value if math.isfinite(value) else None
    if kind.__name__ in ("NAType", "NaTType"):  # pd.NA, pd.NaT
        return None
    if isinstance(value, dict):
        return {_key(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, Decimal):
        return _plain(float(value))
    if isinstance(value, bool):  # subclasses of the JSON scalars (numpy's float64, a str Enum)
        return bool(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return _plain(float(value))
    if isinstance(value, str):
        return str.__str__(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "item"):  # numpy scalars
        return _plain(value.item())
    return str(value)


def to_rows(batch: Any) -> List[Dict[str, Any]]:
    """A list of dicts or a pandas DataFrame as the plain JSON rows that are sent and fingerprinted:
    NaN, infinities and missing markers become null, numpy scalars become Python numbers, decimals
    floats, timestamps ISO text."""
    if hasattr(batch, "astype") and hasattr(batch, "to_dict") and hasattr(batch, "columns"):
        if batch.columns.duplicated().any():
            names = sorted({str(c) for c in batch.columns[batch.columns.duplicated()]})
            raise ValueError(f"the DataFrame has duplicate column names ({', '.join(names)}); a row cannot hold both")
        records = batch.astype(object).where(batch.notna(), None).to_dict("records")
    elif isinstance(batch, (list, tuple)):
        records = list(batch)
    else:
        raise TypeError("pass a list of dicts or a pandas DataFrame")
    return [_plain(r) for r in records]


def columns_of(rows: List[Dict[str, Any]]) -> List[str]:
    """Every column that appears in any row, in order of first appearance. The service reads the
    columns from the first row when none are sent, so a record that omits an optional key would
    otherwise hide that column from the whole batch."""
    return list(dict.fromkeys(key for row in rows for key in row))


class HealResult:
    """What one batch came back as. Unpacks like a tuple:
    ``clean, quarantined, repairs, alerts, receipt = result``.

    ``repairs`` lists every proven repair with ``applied`` True (it changed the rows) or False (it is
    only proposed, as in ``quarantine_only`` mode). ``quarantined`` lists ``{index, row, reason}``: the
    row exactly as sent, its position in the batch, and why it was held back."""

    def __init__(self, raw: Dict[str, Any], sent_rows: List[Dict[str, Any]], client: Any = None,
                 baselined: bool = False, source_id: str = "", batch_id: str = "") -> None:
        self.raw = raw
        self.sent_rows = sent_rows
        self.baselined = baselined
        self.source_id = source_id
        self.sent_batch_id = batch_id  # the id the caller sent, "" when it left that to the service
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

    @property
    def proposals(self) -> List[Dict[str, Any]]:
        """The repairs this batch could not prove and a person may approve (``UASRClient.approve_proposal``): each
        has a ``proposal_id``, its ``status`` (pending, rejected or revoked; approved when ``quarantine_only`` held a
        repair somebody had approved) and ``times_seen``. The batch was held as sent; once a proposal is approved the
        next batch that still proves it is repaired."""
        return [r for r in self.repairs if not r["applied"] and r.get("proposal_id")]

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
        return self._client._verify_receipt(self.receipt, self.sent_rows, self.clean_rows, self.quarantined_rows,
                                            response=self.raw, source_id=self.source_id or None,
                                            mode=self.mode or None, batch_id=self.sent_batch_id or None)

    def changed_rows(self) -> List[str]:
        """Why the rows of this heal are not the rows that were sent ([] when they are the same rows).

        ``quarantine_only`` promises that nothing changes: every row comes back either clean or held,
        with the content it was sent with, so the clean rows are the sent rows minus the held ones, in
        order. A service that breaks that promise (an older one that ignores the mode, or a standing
        transform it applies regardless) is caught here, whatever its receipt says."""
        sent = self.sent_rows
        held: Dict[int, Any] = {}
        for q in self.quarantined_rows:
            i = q.get("index")
            if not isinstance(i, int) or isinstance(i, bool) or not 0 <= i < len(sent) or i in held:
                return [f"a held row names position {i!r}, which is not a distinct position in the batch"]
            held[i] = q.get("row")
            if canonical_bytes(held[i]) != canonical_bytes(sent[i]):
                return [f"held row {i} is not the row that was sent"]
        kept = [row for i, row in enumerate(sent) if i not in held]
        if len(kept) != len(self.clean_rows):
            return [f"{len(self.clean_rows)} rows came back clean, but {len(kept)} were sent and not held"]
        for j, (was, now) in enumerate(zip(kept, self.clean_rows)):
            if canonical_bytes(was) != canonical_bytes(now):
                return [f"clean row {j} is not the row that was sent"]
        return []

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
