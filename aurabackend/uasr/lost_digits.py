"""Digits that a column's numbers lose at the source while their type stays (BUG-724, BUG-725).

12.99 arrives as 13, the id 2004886124585450602 as the float next to it (...496) or as what a spreadsheet keeps of it
(...000), the ZIP code '01917' as '1917'. The range, the mean and the histogram hardly move. What moves is which digits
the column uses: 297 of the baseline's 300 prices are not whole, and of a load's 300 not one.
"""
from __future__ import annotations

import math
from collections import Counter
from typing import Any, Collection, Dict, List, Optional

import numpy as np

from .number_text import _NUMBER, _WHOLE

_STEPS = range(9, -7, -1)  # powers of ten, from a billion down to a millionth
_CHANCE = 1e-6 / (len(_STEPS) + 1)  # once in a million clean loads, as everywhere in the detector


def _number(value: Any) -> Any:
    if isinstance(value, str):
        value = value.strip()
        if _WHOLE.fullmatch(value) and len(value) < 40:
            return int(value)
        return float(value) if _NUMBER.fullmatch(value) else None
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def digits_used(values: Collection[Any]) -> Dict[str, List[int]]:
    """How many of the numbers among ``values`` use which digits, as [different ones, rows]: "0" those that are not
    whole, "2" those that are no multiple of 100, "-1" those with more than one decimal place, "float" the whole numbers
    that no float holds, "full" those with as many digits as a float has room for, "all" every number. A 0 has no digits
    and is left out."""
    rows = Counter(n for v in values if (n := _number(v)) and abs(n) < 1e40)
    whole = [n for n in rows if isinstance(n, int)]
    counts = np.array([*(rows[n] for n in whole), *(c for n, c in rows.items() if isinstance(n, float))], dtype=np.int64)
    ints = np.array(whole, dtype=np.int64 if all(-2 ** 63 < n < 2 ** 63 for n in whole) else object)
    floats = np.array([n for n in rows if isinstance(n, float)], dtype=float)
    with np.errstate(over="ignore"):
        single = bool((floats.astype(np.float32) == floats).all())
    # 0.1 + 0.2 is no number with 17 decimal places, and 12.989999771118164 is what a 32-bit float holds of 12.99.
    noise = np.abs(floats) * (2.0 ** -24 if single else 1e-13)
    near = np.round(floats)
    broken = np.abs(near - floats) > noise
    no_int, no_float = np.zeros(len(ints), dtype=bool), np.zeros(len(floats), dtype=bool)
    used = {"all": np.ones(len(rows), dtype=bool),
            # A float has room for 53 binary digits, from the first to the last that is not 0.
            "float": np.concatenate([np.abs(ints) // (ints & -ints) >= 2 ** 53, no_float])}
    for k in _STEPS:
        if k > 0:
            used[str(k)] = np.concatenate([ints % 10 ** k != 0, broken | (np.fmod(near, 10.0 ** k) != 0)])
        else:
            used[str(k)] = np.concatenate([no_int, np.abs(np.round(floats, -k) - floats) > noise])
    if single and len(floats):
        six = 10.0 ** (5 - np.floor(np.log10(np.abs(floats))))
        used["full"] = np.concatenate([no_int, np.abs(np.round(floats * six) / six - floats) > noise])
    else:
        used["full"] = used["-6"]
    return {key: [int(which.sum()), int(counts[which.astype(bool)].sum())] for key, which in used.items() if which.any()}


def _so_few_by_chance(x: int, n1: int, c: int, n0: int) -> float:
    """The probability that at most ``x`` of ``n1`` values are of a kind that ``c`` of ``n0`` others are, if all are
    drawn alike: the lower tail of the hypergeometric distribution."""
    kind, other = c + x, (n0 - c) + (n1 - x)

    def ways(n: int, k: int) -> float:
        return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)

    term = tail = math.exp(ways(kind, x) + ways(other, n1 - x) - ways(kind + other, n1))
    for k in range(x, max(0, n1 - other), -1):
        term *= k * (other - n1 + k) / ((kind - k + 1) * (n1 - k + 1))
        tail += term
    return tail


def lost_digits(was: Dict[str, List[int]], now: Dict[str, List[int]], spread: float) -> Optional[str]:
    """What shows that a column's numbers have lost digits against its baseline, or None. ``spread``: its standard
    deviation there."""
    none = [0, 0]
    all0, all1 = was.get("all", none), now.get("all", none)
    if not all0[1] or not all1[1]:
        return None
    # A measurement, where a few digits less are no loss.
    full = 2 * was.get("full", none)[1] > all0[1]
    for key in ("float", *map(str, _STEPS)):
        c, x = was.get(key, none), now.get(key, none)
        # Digits that most rows had and nearly none has now. In a column that is often whole, the share of whole values
        # moves with what a load is about.
        if 2 * c[1] < all0[1] or 10 * x[1] * all0[1] >= c[1] * all1[1]:
            continue
        # What is small against the spread of a measurement, or behind the fourth decimal place, is no loss.
        if key != "float" and (full or int(key) < -4) and 10.0 ** int(key) < spread / 10:
            continue
        # Of the rows and of the different values: ten rows with one price are one observation, and in many rows the
        # few whole prices repeat while the others don't.
        if max(_so_few_by_chance(x[i], all1[i], c[i], all0[i]) for i in (0, 1)) >= _CHANCE:
            continue
        now_so, was_so = f"{all1[1] - x[1]} of {all1[1]} values", f"in the baseline {all0[1] - c[1]} of {all0[1]}"
        if key == "float":
            return f"{now_so} are whole numbers that a float holds exactly, {was_so}: their last digits may be rounded"
        k = int(key)
        if k > 0:
            return f"{now_so} are multiples of {10 ** k:,}, {was_so}"
        if k == 0:
            return f"{now_so} are whole numbers, {was_so}"
        return f"{now_so} have at most {-k} decimal place{'s' if k < -1 else ''}, {was_so}"
    return None


def lost_zeros(values: Collection[Any], rules: Optional[List[str]], n0: int) -> Optional[str]:
    """What shows that the codes of a text column have lost the zeros they began with ('1917' for '01917'), or None.
    ``rules``: how the column writes its numbers (``number_text.writing_rules``), ``n0``: how many different ones the
    baseline has, every one of them long enough."""
    if not rules or not all(rule[0] == "0" and rule[-1] == "d" for rule in rules):
        return None
    width = min(int(rule[1:-1]) for rule in rules)
    codes = {v for v in values if isinstance(v, str) and v.isascii() and v.isdigit()}
    short = [v for v in codes if len(v) < width]
    if not short or _so_few_by_chance(len(codes) - len(short), len(codes), n0, n0) >= _CHANCE:
        return None
    return (f"{len(short)} of {len(codes)} different codes have fewer than {width} digits (e.g. {min(short)!r}), "
            f"in the baseline 0 of {n0}")
