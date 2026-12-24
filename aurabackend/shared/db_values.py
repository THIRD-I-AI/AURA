"""What a database driver hands over, in a form that JSON, UASR and a Parquet file can carry."""
from __future__ import annotations

import contextlib
import json
import math
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, List


def as_text(value: Any) -> str:
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        with contextlib.suppress(UnicodeDecodeError):
            text = raw.decode()
            if "".join(text.split()).isprintable():
                return text
        return "0x" + raw.hex()
    if isinstance(value, timedelta):  # Python writes minus one hour as "-1 day, 23:00:00", which no database reads back
        seconds, micros = divmod(abs(value) // timedelta(microseconds=1), 1_000_000)
        sign, fraction = "-" if value < timedelta(0) else "", f".{micros:06d}" if micros else ""
        return f"{sign}{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}{fraction}"
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(json_safe(value), default=float)
    return str(value)


def json_safe(value: Any) -> Any:
    """``value`` with nothing in it that JSON cannot write: one such cell fails the whole answer (BUG-491, BUG-694).

    An amount stays a Decimal, which FastAPI writes as a number."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, (float, Decimal)):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {as_text(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    return as_text(value)


def text_column(values: List[Any]) -> Any:
    import pyarrow as pa

    return pa.array([None if v is None else as_text(v) for v in values], type=pa.string())


def arrow_column(values: List[Any], *, nan_is_null: bool = False) -> Any:
    """A column that DuckDB reads as the values it was made of.

    As text if Arrow has no one type for them (UUIDs, mixed types, whole numbers from 2**63) or they need more
    than DuckDB's 38 digits: from Parquet it reads such an amount as another number, from memory not at all."""
    import pyarrow as pa

    with contextlib.suppress(pa.ArrowException, TypeError, ValueError, OverflowError):
        column = pa.array(values, from_pandas=nan_is_null)
        if not pa.types.is_decimal256(column.type):
            return column
    return text_column(values)
