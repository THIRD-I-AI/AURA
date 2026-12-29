"""How a text column writes its numbers (BUG-722).

"01917" and 1917 are the same number and two different ZIP codes. When a column that was text arrives as numbers, a
number does not say how it was written, but the baseline's texts do: ``writing_rules`` names every way of writing
numbers that gives all of them, and ``written`` writes a number only if all these ways give the same text.
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, Collection, List, Optional

import numpy as np

_NUMBER = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
# "1,234" and "$5.00" are numbers too, and no rule below writes them.
_DRESSING = re.compile(r"[$€£¥%,'()_+\s]")
_DRESSED = re.compile(r"[\d.eE+\-$€£¥%,'()_\s]+")
_WHOLE = re.compile(r"-?[0-9]+")
_PLAIN = re.compile(r"0|-?[1-9][0-9]*")
_FIXED = re.compile(r"-?(?:0|[1-9][0-9]*)\.([0-9]+)")
_FLAGS = {"true": ("false", "true"), "True": ("False", "True"), "TRUE": ("FALSE", "TRUE")}


def carries(value: Any, places: int = 0) -> bool:
    """Whether a number of this size arrives with that many decimal places. A float has room for 2**53 steps: above
    that, 9007199254740993 arrives as 9007199254740992."""
    return isinstance(value, int) or abs(value) * 10.0 ** places < 2.0 ** 53


def may_be_single(floats: Collection[float], places: Optional[int]) -> bool:
    """Whether 32-bit floats may have rounded these numbers of a column with ``places`` decimal places, None if unknown
    (BUG-723). Such a float has room for 2**24 steps, and one value it cannot hold shows that these are none.

    Rounding leaves k zeros at the end of a number's 24 binary digits once in 2**k numbers. Round amounts (25,000,000)
    have so many zeros in every value that rounding would leave them less than once in a million batches."""
    sizes = np.unique(np.abs(np.asarray(list(floats), dtype=float)))
    with np.errstate(over="ignore"):
        if not (sizes.astype(np.float32) == sizes).all():
            return False
    wide = sizes[sizes > 0] if places is None else sizes[sizes * 10.0 ** places >= 2.0 ** 24]
    digits = (np.frexp(wide)[0] * 2 ** 24).astype(np.int64)
    zeros = np.log2(digits & -digits)
    return bool(wide.size and wide.size * zeros.min() < 20)


def writing_rules(values: Collection[Any]) -> List[str]:
    """The ways of writing a number that give every number among ``values``, a text column's: ``d`` (1917), ``05d``
    (01917), ``.2f`` (48.00), ``repr`` (48.0) and ``shortest`` (48); for true and false the word for true."""
    texts = {v for v in values if isinstance(v, str)}
    for word, pair in _FLAGS.items():
        if texts and texts <= set(pair):
            return [word]
    numbers = {t for t in texts if _DRESSED.fullmatch(t) and _NUMBER.fullmatch(_DRESSING.sub("", t))}
    if not numbers or not all(_NUMBER.fullmatch(t) for t in numbers):
        return []
    if all(_WHOLE.fullmatch(t) for t in numbers):
        rules = ["d"] if all(_PLAIN.fullmatch(t) for t in numbers) else []
        width, longest = min(map(len, numbers)), max(map(len, numbers))
        padded = any(len(t) > 1 and t[0] == "0" for t in numbers)
        # A longer one than the width is a number that outgrew it. With no zero in front, only one length for all
        # speaks for a code of a fixed length.
        if (width > 1 and (padded or width == longest)
                and not any(t[0] == "-" or (len(t) > width and t[0] == "0") for t in numbers)):
            rules.append(f"0{width}d")
        return rules
    fixed = [_FIXED.fullmatch(t) for t in numbers]
    places = {len(m.group(1)) for m in fixed if m}
    rules = [f".{places.pop()}f"] if all(fixed) and len(places) == 1 else []
    return rules + [rule for rule in ("repr", "shortest") if all(_text(float(t), rule) == t for t in numbers)]


def _places(rule: str) -> int:
    """The decimal places a float needs room for before ``rule`` may write it. ``repr`` and ``shortest`` do not say how
    many the text had, so they ask for four."""
    return int(rule[1:-1]) if rule.endswith("f") else 0 if rule.endswith("d") else 4


def decimal_places(rules: Collection[str]) -> Optional[int]:
    """The decimal places of a column's numbers by its ``rules``, or None if these do not say."""
    return next((_places(rule) for rule in rules if rule[-1] in "df"), None)


def _text(value: Any, rule: str) -> Optional[str]:
    """``value`` written by ``rule``, or None if that rule has no text for exactly this value."""
    if rule in _FLAGS:
        return _FLAGS[rule][value] if isinstance(value, bool) else None
    if isinstance(value, bool) or not carries(value, _places(rule)):
        return None
    if rule.endswith("d"):
        return format(int(value), rule) if value == int(value) and (value >= 0 or rule == "d") else None
    text = repr(float(value)) if isinstance(value, float) else f"{value}.0"  # numpy's repr is "np.float64(48.0)"
    if rule.endswith("f"):
        fixed = f"{Decimal(text):{rule}}"
        return fixed if Decimal(fixed) == Decimal(text) else None
    if "e" in text:
        return None  # 1e-05, where the column may have written 0.00001
    return text.removesuffix(".0") if rule == "shortest" else text


def written(value: Any, rules: Collection[str]) -> Optional[str]:
    """``value`` as the column writes it, or None if its rules do not all give the same text."""
    texts = {_text(value, rule) for rule in rules}
    return texts.pop() if len(texts) == 1 else None


def why_not_cast(value: Any, target: str, rules: Optional[Collection[str]]) -> str:
    """What stands in the way of casting ``value`` back to ``target``, or "" if the value itself says it."""
    if target not in ("int", "str"):
        return ""
    if target == "str" and rules is None:
        return ("the baseline does not hold how this column writes its numbers: it has no text there, or is from before "
                "UASR kept that")
    needs = [_places(rule) for rule in rules or () if rule not in _FLAGS] if target == "str" else [0]
    if isinstance(value, float) and needs and not any(carries(value, places) for places in needs):
        return "a float of this size is rounded, so digits may be missing"
    if target == "int":
        return ""
    texts = sorted({t for rule in rules or () if (t := _text(value, rule)) is not None})
    if len(texts) > 1:
        return f"in this column it may have been {' or '.join(map(repr, texts))}"
    return "the texts of the baseline do not show how this column would write it"
