"""A step compares, sorts and adds up numbers as numbers.

BUG-746: a total over the whole table was refused. BUG-747: a filter's 4.5 became 5 beside whole numbers, and one
"N/A" made a column of numbers text, in which 9 is more than 10. BUG-748: "$1,200.50" could not be made a number.
"""
from __future__ import annotations

import csv

import duckdb
import pytest

from pipeline.engine import PipelineEngine
from pipeline.models import ProcessingStep


def _filter(column, operator, value=""):
    return {"type": "filter", "config": {"column": column, "operator": operator, "value": value}}


def _sort(column, direction="ASC"):
    return {"type": "sort", "config": {"column": column, "direction": direction}}


def _total(*functions, column="price", by=()):
    return {"type": "aggregate", "config": {
        "group_by": by, "aggregations": [{"function": f, "column": column, "alias": f.lower()} for f in functions]}}


def _to(kind, column="price"):
    return {"type": "cast_type", "config": {"column": column, "new_type": kind}}


def _run(con, *steps):
    sql, _, skipped = PipelineEngine().build_select(con, "t", [ProcessingStep(**s) for s in steps])
    assert skipped == 0
    result = con.execute(sql)
    names = [d[0] for d in result.description]
    return [dict(zip(names, row)) for row in result.fetchall()]


@pytest.fixture
def file(tmp_path):
    """A table with these prices, read from a CSV file like an upload."""
    def read(*prices):
        path = tmp_path / "t.csv"
        with path.open("w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerows([("id", "shop", "price"), *((i, "ab"[i % 2], p) for i, p in enumerate(prices, 1))])
        con = duckdb.connect()
        con.execute(f"CREATE TABLE t AS SELECT * FROM read_csv_auto('{path.as_posix()}')")
        return con
    return read


def _ids(rows):
    return [r["id"] for r in rows]


# ── BUG-747: an "N/A" among numbers changes no more than an empty cell does ───

STEPS = {
    "more than": _filter("price", ">", "9.5"),
    "at most": _filter("price", "<=", 10),
    "equal": _filter("price", "=", "10"),
    "not equal": _filter("price", "!=", "10"),
    "one of": _filter("price", "IN", "9, 10.0"),
    "none of": _filter("price", "NOT IN", ["9", "10"]),
    "with a price": _filter("price", "IS NOT NULL"),
    "without a price": _filter("price", "IS NULL"),
    "cheapest first": _sort("price"),
    "dearest first": _sort("price", "DESC"),
    "totals": _total("SUM", "AVG", "MIN", "MAX", "MEDIAN", "STDDEV", "COUNT"),
    "totals by shop": {**_total("SUM", "MAX", "COUNT", by=["shop"])},
    "rank": {"type": "window", "config": {"function": "RANK", "order_by": "price", "alias": "rank"}},
    "running maximum": {"type": "window", "config": {
        "function": "MAX", "column": "price", "order_by": "id", "partition_by": ["shop"], "alias": "so far"}},
    "pivot": {"type": "pivot", "config": {"values_column": "price", "pivot_column": "shop", "agg_function": "MAX"}},
}
IN_PLACE = {
    "fill with a number": {"type": "fill_missing", "config": {"column": "price", "fill_value": "7"}},
    "fill with the average": {"type": "fill_missing", "config": {"column": "price", "strategy": "mean"}},
    "fill all": {"type": "fill_missing", "config": {"column": "*"}},
    "to decimals": _to("DOUBLE"),
    "to whole numbers": _to("INTEGER"),
}
PRICES = ["9", "250", None, "10.5", "10", "-3"]


def _with(mark):
    return [mark if p is None else p for p in PRICES]


def _sorted(rows):
    return sorted(rows, key=lambda r: str(list(r.values())[0]))


@pytest.mark.parametrize("mark", ["N/A", "-", "null", "None", "#N/A", "NaN"])
@pytest.mark.parametrize("name", STEPS)
def test_a_mark_for_no_value_counts_as_an_empty_cell(file, name, mark):
    got, wanted = (_run(file(*_with(m)), STEPS[name]) for m in (mark, ""))
    for rows in (got, wanted):
        for row in rows:
            row.pop("price", None)  # What the step does not change is still the text of the file.
    assert wanted
    assert got == wanted if name.endswith("first") else _sorted(got) == _sorted(wanted)


@pytest.mark.parametrize("mark", ["N/A", "NaN"])
@pytest.mark.parametrize("name", IN_PLACE)
def test_a_mark_for_no_value_is_filled_and_converted_like_an_empty_cell(file, name, mark):
    got, wanted = (_run(file(*_with(m)), IN_PLACE[name]) for m in (mark, ""))
    assert got == wanted


def test_the_text_of_the_file_is_still_there(file):
    con = file("9", "N/A", "10")
    assert [r["price"] for r in _run(con, _sort("price", "DESC"))] == ["10", "9", "N/A"]
    assert _ids(_run(con, _filter("price", "=", "N/A"))) == [2]
    assert _ids(_run(con, _filter("price", "!=", "N/A"))) == [1, 3]
    assert _ids(_run(con, _filter("price", "LIKE", "%A"))) == [2]
    assert _ids(_run(con, {"type": "filter", "config": {"condition": "price <> 'N/A'"}})) == [1, 3]


def test_dates_with_a_gap_are_dates(file):
    con = file("2026-02-01", "N/A", "2026-1-5", "2025-12-31 08:00")
    assert _ids(_run(con, _sort("price", "DESC"))) == [1, 3, 4, 2]
    assert _ids(_run(con, _filter("price", ">=", "2026-01-01"))) == [1, 3]
    assert _run(con, _total("MIN", "COUNT"))[0]["count"] == 3


# ── BUG-747: the number of a filter ───────────────────────────────────────────

@pytest.mark.parametrize("operator,value,ids", [
    (">", "4.5", [2, 4]), (">=", 4.5, [2, 4]), ("<", "4.5", [1, 3]), ("<=", " 4.9 ", [1, 3]),
    ("=", "4.5", []), ("!=", "4.6", [1, 2, 3, 4]), ("IN", "4.4, 3", [3]), ("NOT IN", ["4.6"], [1, 2, 3, 4]),
    ("<", 99999999999999999999, [1, 2, 3, 4]), (">", "1e-1", [1, 2, 3, 4]), (">", "-0.5", [1, 2, 3, 4]),
])
def test_a_filter_does_not_round_its_number_to_the_column(file, operator, value, ids):
    assert _ids(_run(file(4, 5, 3, 5), _filter("price", operator, value))) == ids


@pytest.mark.parametrize("value", ["5) OR (1=1", "5 OR 1=1", "5; DROP TABLE t", "٥", "nan"])
def test_only_a_plain_number_stands_without_quotes(file, value):
    with pytest.raises(duckdb.ConversionException, match="Could not convert string"):
        _run(file(4, 5), _filter("price", ">", value))


# ── BUG-747: text that is no number is not compared letter by letter ──────────

@pytest.mark.parametrize("cells", [
    ["$9", "$10"], ["900", "1,200"], ["9%", "10%"], ["9,50", "10,00"], ["(5)", "10"], ["€ 5", "10"], ["31/12/2026", "N/A"],
])
@pytest.mark.parametrize("step", [
    _filter("price", ">", "5"), _filter("price", "=", "5"), _sort("price"), _total("MAX"), STEPS["rank"], STEPS["pivot"],
], ids=["more", "equal", "sort", "maximum", "rank", "pivot"])
def test_a_column_of_amounts_in_another_form_says_so(file, cells, step):
    named = next(c for c in cells if not c.isdigit())
    with pytest.raises(ValueError) as refused:
        _run(file(*cells), step)
    assert f"'price' is text such as {named!r}, which does not count as a number or a date" in str(refused.value)


def test_an_empty_mark_among_such_amounts_has_no_value(file):
    con = file("$9", "N/A", "$10")
    assert _ids(_run(con, _filter("price", "IS NOT NULL"))) == [1, 3]
    assert _run(con, _total("COUNT")) == [{"count": 2}]
    fill = {"type": "fill_missing", "config": {"column": "price", "fill_value": "$0"}}
    assert [r["price"] for r in _run(con, fill, _to("DOUBLE"))] == [9, 0, 10]


@pytest.mark.parametrize("cells", [["9 kg", "10 kg"], ["S", "10"], ["9", "TBD"], ["01917", "123"], ["Ann", "Bob"]])
def test_text_is_neither_more_nor_less_than_a_number(file, cells):
    with pytest.raises(ValueError, match="'price' is text, which is neither more nor less than the number 5"):
        _run(file(*cells), _filter("price", ">", 5))


def test_codes_and_names_are_still_text(file):
    codes = file("10001", "01917", "20002")
    assert _ids(_run(codes, _filter("price", ">=", "10001"))) == [1, 3]
    assert _ids(_run(codes, _filter("price", "=", "01917"))) == [2]
    assert _ids(_run(codes, _filter("price", "=", "1917"))) == []
    assert _ids(_run(codes, _sort("price"))) == [2, 1, 3]
    names = file("Cy", "Ann", "Na", "Bob")
    assert _ids(_run(names, _sort("price"))) == [2, 4, 1, 3]
    assert _ids(_run(names, _filter("price", ">", "Bz"))) == [1, 3]
    assert _run(names, _total("MIN", "MAX", "COUNT")) == [{"min": "Ann", "max": "Na", "count": 4}]


def test_numbers_that_a_database_holds_as_text():
    con = duckdb.connect()
    con.execute("CREATE TABLE t AS SELECT * FROM (VALUES (1, '1.9'), (2, '1.10'), (3, '10')) t(id, price)")
    assert _ids(_run(con, _sort("price", "DESC"))) == [3, 1, 2]
    assert _ids(_run(con, _filter("price", "=", "1.1"))) == []
    assert _ids(_run(con, _filter("price", "=", "1.10"))) == [2]


# ── BUG-748: amounts become numbers ───────────────────────────────────────────

@pytest.mark.parametrize("cells,numbers", [
    (["$9", "$1,200.50", "N/A"], [9, 1200.5, None]),
    (["1,200", "900", "12,000,000"], [1200, 900, 12000000]),
    (["1.200,50 €", "9 €", "0,5 €"], [1200.5, 9, 0.5]),
    (["($1,200)", "$ (5.00)", "-$3", "7"], [-1200, -5, -3, 7]),
    (["1 200,5", "7"], [1200.5, 7]),
    (["£.50", "£3.459"], [0.5, 3.459]),
    (["9", "none", "1e3"], [9, None, 1000]),
])
def test_amounts_are_converted_and_then_sorted(file, cells, numbers):
    con = file(*cells)
    assert [r["price"] for r in _run(con, _to("DOUBLE"))] == numbers
    largest_first = sorted((n for n in numbers if n is not None), reverse=True)
    assert [r["price"] for r in _run(con, _to("DOUBLE"), _sort("price", "DESC"))][:len(largest_first)] == largest_first


@pytest.mark.parametrize("cells", [
    ["1.200 €", "900 €"], ["$1,200", "$3.459"], ["1,2,3", "4"], ["9,50", "1,234.5"], ["12%", "5%"], ["9", "TBD"],
])
def test_what_can_be_read_in_two_ways_is_not_guessed(file, cells):
    with pytest.raises(duckdb.ConversionException, match="Could not convert string"):
        _run(file(*cells), _to("DOUBLE"))


# ── BUG-746: one row for the whole table ──────────────────────────────────────

@pytest.mark.parametrize("by", [[], None, [""]])
def test_a_total_needs_no_groups(file, by):
    assert _run(file(9, 10), _total("COUNT", column="*", by=by)) == [{"count": 2}]


def test_an_aggregate_without_a_calculation_is_refused(file):
    with pytest.raises(ValueError, match="no aggregations"):
        _run(file(9, 10), _total(by=["shop"]))
