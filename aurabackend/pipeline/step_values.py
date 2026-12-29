"""The values that a step compares, puts in order or calculates with, as SQL.

One "N/A" makes DuckDB read a column of numbers as text, and text is ordered letter by letter: 9 is more than 10,
and "N/A" is more than both (BUG-747). Here such an "N/A" counts as an empty cell.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Mapping, NamedTuple, Optional, Sequence, Tuple

from shared.sql_identifiers import quote_identifier, quote_literal

NUMBER_TYPE = re.compile(r"U?(TINY|SMALL|BIG|HUGE)INT|U?INTEGER|FLOAT|DOUBLE|DECIMAL\(\d+,\d+\)|BIGNUM")
_NUMBER = re.compile(r"[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)(e[+-]?[0-9]+)?", re.IGNORECASE)
_NO_VALUE = ", ".join(map(quote_literal, (
    "", "-", "--", "?", "na", "n/a", "#n/a", "<na>", "n.a.", "nan", "none", "null", "nil", "\\n")))

# What TRY_CAST reads. Codes like 01917 are no numbers: DuckDB reads those as text without an "N/A" too.
_DATE = r"\d{4}[/-]\d{1,2}[/-]\d{1,2}"
_FORMS = {
    "BIGINT": r"[+-]?(0|[1-9]\d*)",
    "DOUBLE": r"[+-]?((0|[1-9]\d*)(\.\d*)?|\.\d+)(e[+-]?\d+)?",
    "DATE": _DATE,
    "TIMESTAMP": _DATE + r"([ t]\d{1,2}:\d{2}(:\d{2}(\.\d+)?)?)?",
}


def _amount(thousands: str, decimal: str) -> str:
    return rf"[+-]?((0|[1-9]\d{{0,2}}({thousands}\d{{3}})+|[1-9]\d*)({decimal}\d*)?|{decimal}\d+)"


# Forms of a bare cell (see _bare) that TRY_CAST does not read: 1,200.50 and 1.200,50, 12% and 31/12/2026.
_POINT, _COMMA = _amount(",", r"\."), _amount(r"\.", ",")
_OTHER_FORM = rf"({_POINT}|{_COMMA})%?|\d{{1,2}}[/.-]\d{{1,2}}[/.-]\d{{4}}.*|\d{{1,2}}/\d{{1,2}}/\d{{2}}(\D.*)?"


class Values(NamedTuple):
    sql: str
    kind: str
    unclear: Optional[str] = None
    """A cell of a text column that holds nothing but numbers or dates, some in a form like this one."""


def is_number(value: Any) -> bool:
    return _NUMBER.fullmatch(str(value).strip()) is not None


def literal(value: Any, kind: str) -> str:
    """SQL for a setting that values of type ``kind`` are compared with.

    A number stands without quotes. In quotes it takes the type of the column, and beside whole numbers 4.5 becomes 5.
    """
    return str(value).strip() if NUMBER_TYPE.fullmatch(kind) and is_number(value) else quote_literal(value)


def has_no_value(column: str) -> str:
    """SQL that is true for a cell of a text column with "N/A" or the like."""
    return f"lower(trim({quote_identifier(column)})) IN ({_NO_VALUE})"


def _bare(column: str) -> str:
    """SQL for a cell without currency signs and spaces, and with a minus for parentheses: $ (5) is -5."""
    return (f"regexp_replace(regexp_replace({quote_identifier(column)}, '[$€£¥\\s\u00a0\u202f]', '', 'g'), "
            r"'^\((.+)\)$', '-\1')")


def _check(conn: Any, chain: str, source: str, columns: Sequence[str]) -> Dict[str, Tuple[Any, ...]]:
    """For each text column: is there a cell without a value, do all others fit each of _FORMS, do they fit
    _OTHER_FORM, and a cell that is no plain number."""
    tests = []
    for column in columns:
        name, cell = quote_identifier(column), f"lower(trim({quote_identifier(column)}))"
        with_value = f"FILTER (NOT {has_no_value(column)})"
        tests.append(f"bool_or({has_no_value(column)})")
        tests += [f"bool_and(CASE WHEN regexp_full_match({cell}, {quote_literal(form)}) "
                  f"THEN TRY_CAST({name} AS {kind}) IS NOT NULL ELSE false END) {with_value}"
                  for kind, form in _FORMS.items()]
        tests.append(f"bool_and(regexp_full_match({_bare(column)}, {quote_literal(_OTHER_FORM)})) {with_value}")
        tests.append(f"any_value({name}) FILTER (NOT {has_no_value(column)} "
                     f"AND NOT regexp_full_match({cell}, {quote_literal(_FORMS['DOUBLE'])}))")
    if not tests:
        return {}
    found = conn.execute(f"{chain}SELECT {', '.join(tests)} FROM {source}").fetchall()[0]
    each = len(tests) // len(columns)
    return {column: found[i * each:(i + 1) * each] for i, column in enumerate(columns)}


def read(conn: Any, chain: str, table: str, columns: Mapping[str, str], *, ordered: bool = False) -> Dict[str, Values]:
    """The values of ``columns`` (name -> type) of ``table``, which the WITH clause ``chain`` may define.

    ``ordered``: the step puts them in order or calculates with them. Then text that holds only numbers counts as
    numbers without any "N/A" too.
    """
    values = {c: Values(quote_identifier(c), kind) for c, kind in columns.items()}
    table = quote_identifier(table)
    decimal = [c for c, kind in columns.items() if kind in ("DOUBLE", "FLOAT")]
    if decimal:
        tests = ", ".join(f"bool_or(isnan({quote_identifier(c)}))" for c in decimal)
        for column, has_nan in zip(decimal, conn.execute(f"{chain}SELECT {tests} FROM {table}").fetchall()[0]):
            if has_nan:
                values[column] = Values(f"NULLIF({quote_identifier(column)}, 'nan')", columns[column])
    # The first rows show of most text that it is no number, and only the rest is worth reading to the end.
    first = _check(conn, chain, f"(SELECT * FROM {table} LIMIT 1000)", [c for c, k in columns.items() if k == "VARCHAR"])
    text = [c for c, (_, *fits, _) in first.items() if not all(fit is False for fit in fits)]
    for column, (some_without, *fits, other_form, example) in _check(conn, chain, table, text).items():
        kind = next((kind for kind, fit in zip(_FORMS, fits) if fit), None)
        if kind is None and other_form:
            cell = f"CASE WHEN {has_no_value(column)} THEN NULL ELSE {quote_identifier(column)} END"
            values[column] = Values(cell, "VARCHAR", unclear=example)
        elif kind and (some_without or ordered):
            values[column] = Values(f"TRY_CAST({quote_identifier(column)} AS {kind})", kind)
    return values


def only_codes(conn: Any, chain: str, table: str, column: str, number: str) -> bool:
    """Whether the text ``column`` holds only codes with as many digits as ``number``.

    Among those, and nowhere else, the order of letters is the order of numbers.
    """
    if not re.fullmatch("[0-9]+", number):
        return False
    code = quote_literal(f"[0-9]{{{len(number)}}}")
    return bool(conn.execute(
        f"{chain}SELECT bool_and(regexp_full_match({quote_identifier(column)}, {code})) FROM {quote_identifier(table)}"
    ).fetchall()[0][0])


def castable(conn: Any, chain: str, table: str, column: str) -> str:
    """SQL for the text ``column`` in a form of which CAST makes numbers, if amounts like $1,200.50 are all it holds.

    1,200 is read as 1200. A column with nothing clearer than 1.200 € stays as it is, and CAST refuses it.
    """
    name, bare, with_value = quote_identifier(column), _bare(column), f"FILTER (NOT {has_no_value(column)})"
    plain, point, comma, dotted = conn.execute(
        f"{chain}SELECT bool_and(TRY_CAST({name} AS DOUBLE) IS NOT NULL) {with_value}, "
        f"bool_and(regexp_full_match({bare}, {quote_literal(_POINT)})) {with_value}, "
        f"bool_and(regexp_full_match({bare}, {quote_literal(_COMMA)})) {with_value}, "
        f"bool_or(contains({name}, '.')) {with_value} FROM {quote_identifier(table)}").fetchall()[0]
    if plain or not (point or comma) or (point and comma and dotted):
        return name
    return f"replace({bare}, ',', '')" if point else f"replace(replace({bare}, '.', ''), ',', '.')"
