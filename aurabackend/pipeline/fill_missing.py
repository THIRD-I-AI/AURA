"""What the "fill missing" step writes into the gaps of a column."""
from __future__ import annotations

import math
import re
from typing import Any, Optional

from shared.sql_identifiers import quote_identifier, quote_literal

STRATEGIES = ("value", "mean", "median")
_NUMBER_TYPE = re.compile(r"U?(TINY|SMALL|BIG|HUGE)INT|U?INTEGER|FLOAT|DOUBLE|DECIMAL\(\d+,\d+\)|BIGNUM")


def _number(text: str) -> Optional[str]:
    """``text`` as a number in SQL, or None. Rendered from the parsed value, never copied (BUG-185).

    A whole number stays whole: filling an integer column with ``0.0`` makes all of it decimal (BUG-710).
    """
    try:
        number = float(text)
    except ValueError:
        return None
    if not math.isfinite(number):  # BUG-497: SQL reads a bare nan or inf as the name of a column
        return f"CAST({quote_literal(repr(number))} AS DOUBLE)"
    if re.fullmatch(r"\s*[+-]?\d+\s*", text):
        return str(int(text))
    return str(int(number)) if number.is_integer() and abs(number) < 2**53 else repr(number)


def fill_value(conn: Any, column: str, kind: str, strategy: str, value: str, *, named: bool) -> Optional[str]:
    """SQL for the gaps of ``column``, whose DuckDB type is ``kind``.

    ``named``: the step names this column, so a value that does not fit it is an error. Otherwise the step
    fills all columns, each with what fits it: None for a column that ``value`` is not meant for.
    """
    numeric = _NUMBER_TYPE.fullmatch(kind) is not None
    number = _number(value)
    if strategy != "value":
        if numeric:
            return f"{'AVG' if strategy == 'mean' else 'MEDIAN'}({quote_identifier(column)}) OVER ()"
        if named:
            raise ValueError(f"the {strategy} needs a number column, and {column!r} is {kind}")
    elif numeric:
        if number is None and named:
            raise ValueError(f"{column!r} is {kind}, and {value!r} is not a number")
        return "0" if not value else number
    if not named and (not value or number is not None):
        return None
    literal = quote_literal(value)
    if kind == "VARCHAR":
        return literal
    if conn.execute(f"SELECT TRY_CAST({literal} AS {kind}) IS NOT NULL").fetchone()[0]:
        return f"CAST({literal} AS {kind})"
    if named:
        raise ValueError(f"{column!r} is {kind}, and {value!r} does not fit it")
    return None
