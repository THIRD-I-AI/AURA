"""BUG-698 to BUG-703: clean loads of ordinary tables raise nothing in UASR.

A pipeline's first load is its baseline, every later one is checked against it, and a
load that UASR finds changed is held: nothing reaches the sink. A column that grows or
varies as such columns do -- an order number kept as text, a UUID, a file name, a year --
must therefore pass, whether each run reads the whole table again or only the new rows,
and after a first load of 3 rows as after one of 300. The values take the way a
pipeline's do: DuckDB's column type, the heal step's own expression, JSON.

The second half holds the other side: what such a column can get wrong is still found.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import random
import uuid

import duckdb
import httpx
import pytest

import metadata_store.db as _metadata_db
from pipeline.heal import RunHealer, _send_expr
from uasr import service
from uasr.db import init_uasr_db
from uasr.drift_detector import DriftDetector
from uasr.models import BatchPayload, DriftType
from uasr.recovery_loop import RecoveryLoop

pytestmark = pytest.mark.pipeline_heal

START = dt.datetime(2026, 1, 1, 6)


def _at(i: int, r: random.Random) -> dt.datetime:
    """The i-th row's time: ten minutes a row, at a random microsecond."""
    return START + dt.timedelta(seconds=600 * i + r.uniform(0, 600))


def _uuid1(i: int) -> str:
    """The ids one INSERT .. SELECT uuid() gives its rows: they differ in the first digits only."""
    t = 0x1F0D3A5_00000000 + i
    return str(uuid.UUID(fields=(t & 0xFFFFFFFF, t >> 32 & 0xFFFF, t >> 48 & 0xFFF | 0x1000, 0x95, 0x64, 0x0242AC120002)))


def _rare(i: int) -> bool:
    """One row in 130: none of a small first load's, a few of every later load's."""
    return i % 130 == 129


# column name, DuckDB type, the value of row i of load k
KINDS = {
    # BUG-698: how letters and digits alternate is chance, and so is a rare form
    "uuid made in bulk": ("id", "UUID", lambda i, k, r: _uuid1(i)),
    "object id": ("_id", "VARCHAR", lambda i, k, r: f"{1_767_250_000 + 86_400 * k:08x}5f3a9c71e2{0xa1b2c3 + i:06x}"),
    "phone": ("phone", "VARCHAR", lambda i, k, r: f"+1 {r.randint(200, 999)}-{r.randint(0, 9999):04d}" + (" x12" if _rare(i) else "")),
    "timestamp": ("created_at", "TIMESTAMP", lambda i, k, r: _at(i, r)),
    "masked card": ("card", "VARCHAR", lambda i, k, r: f"**** **** **** {r.randint(0, 9999):04d}"),
    # BUG-699: ids that grow, however they are kept
    "id in a small first load": ("id", "INTEGER", lambda i, k, r: 1000 + i),
    "number kept as text": ("account_no", "VARCHAR", lambda i, k, r: str(1_000_301 + i)),
    "sum type": ("id", "HUGEINT", lambda i, k, r: 1_000_301 + i),
    "id with wide gaps": ("event_id", "BIGINT", lambda i, k, r: 40_000 + 30 * i + r.randint(0, 29)),
    "new customers": ("customer_id", "INTEGER", lambda i, k, r: r.randint(1, 200 + i)),
    "optional parent": ("parent_id", "INTEGER", lambda i, k, r: r.randint(1, i + 1) if r.random() < 0.3 else None),
    "session": ("session", "UUID", lambda i, k, r: str(uuid.UUID(int=random.Random(r.randint(0, 50 + i)).getrandbits(128)))),
    "visit kept as text": ("visit_id", "VARCHAR", lambda i, k, r: f"V{r.randint(1, 50 + i):05d}"),
    # BUG-700: no repeat so far is no promise
    "email": ("email", "VARCHAR", lambda i, k, r: f"{r.choice(['ana', 'bob', 'cleo'])}{r.randint(1, 9999)}@example.com"),
    "card digits": ("card_last4", "VARCHAR", lambda i, k, r: f"{r.randint(0, 9999):04d}"),
    "code left out at times": ("tax_no", "VARCHAR", lambda i, k, r: None if _rare(i) else f"DE{r.randint(10**8, 10**9 - 1)}"),
    # BUG-701: what a load brings of its own
    "file name": ("source_file", "VARCHAR", lambda i, k, r: f"orders_2026-01-{k + 5:02d}.csv"),
    "quarter": ("fiscal_quarter", "VARCHAR", lambda i, k, r: f"2026-Q{k + 1}"),
    "year": ("fiscal_year", "INTEGER", lambda i, k, r: 2023 + k),
    "month": ("order_month", "INTEGER", lambda i, k, r: 3 + k),
    "month name": ("order_month", "VARCHAR", lambda i, k, r: ["March", "April", "May"][k]),
    "weekday": ("weekday", "VARCHAR", lambda i, k, r: ["Fri", "Sat", "Sun"][k]),
    "date as a number": ("date_key", "INTEGER", lambda i, k, r: int(_at(i, r).strftime("%Y%m%d"))),
    "epoch seconds": ("created_ts", "BIGINT", lambda i, k, r: int(_at(i, r).timestamp())),
    "epoch milliseconds": ("ts", "BIGINT", lambda i, k, r: int(_at(i, r).timestamp() * 1000)),
    "load number": ("batch_id", "INTEGER", lambda i, k, r: 4711 + k),
    # BUG-702: NaN is a missing value, an infinity a value the source writes
    "NaN": ("temp", "DOUBLE", lambda i, k, r: math.nan if r.random() < 0.05 else round(r.gauss(20, 5), 1)),
    "infinity": ("ratio", "DOUBLE", lambda i, k, r: math.inf if r.random() < 0.05 else round(r.random(), 3)),
    # BUG-703: the odd value of another kind
    "zip code": ("zip", "VARCHAR", lambda i, k, r: f"{r.randint(501, 99950):05d}" + ("-0012" if _rare(i) else "")),
    "number or N/A": ("reading", "VARCHAR", lambda i, k, r: "N/A" if _rare(i) else f"{r.gauss(20, 5):.1f}"),
    "size": ("size", "VARCHAR", lambda i, k, r: "XL" if _rare(i) else r.choice(["36", "38", "40"])),
}


def _as_sent(con, name: str, dtype: str, values: list) -> list:
    con.execute(f'CREATE OR REPLACE TABLE t (i INTEGER, "{name}" {dtype})')
    con.executemany("INSERT INTO t VALUES (?, ?)", [(i, v) for i, v in enumerate(values)])
    (dtype,) = [t for c, t, *_ in con.execute("DESCRIBE t").fetchall() if c == name]
    sent = con.execute(f"SELECT {_send_expr(name, dtype)} FROM t ORDER BY i").fetchall()
    return json.loads(json.dumps([v for (v,) in sent]))


def _check(detector: DriftDetector, batch: BatchPayload):
    """The check /uasr/heal makes: the detector's, and the shift test on what it passes."""
    drift = detector.detect(batch)
    return RecoveryLoop(detector=detector).unexplained_shift(drift, batch) or drift


def _rows(name: str, values: list, seed: int = 0) -> list:
    r = random.Random(f"paid-{seed}")
    return [{name: v, "paid": round(r.lognormvariate(3, 0.5), 2)} for v in values]


def _batch(rows: list, bid: str = "b", **metadata) -> BatchPayload:
    return BatchPayload(source_id="s", batch_id=bid, columns=list(rows[0]), rows=rows, metadata=metadata)


@pytest.mark.parametrize("kind", KINDS)
def test_clean_loads_of_an_ordinary_column_raise_nothing(kind):
    name, dtype, value = KINDS[kind]
    found = []
    with duckdb.connect() as con:
        for seed, loads in enumerate([(15, 400, 400), (40, 400, 400), (300, 300, 300), (3, 400, 400)]):
            if kind == "infinity" and loads[0] < 15:
                continue  # the first load holds none: a later one is proof of a change (BUG-579)
            r = random.Random(f"{kind}-{seed}")
            values, ends = [], []
            for k, size in enumerate(loads):
                values += [value(len(values) + j, k, r) for j in range(size)]
                ends.append(len(values))
            rows = _rows(name, _as_sent(con, name, dtype, values), seed)
            for whole_table_again in (True, False):
                detector, start = DriftDetector(), 0
                for k, end in enumerate(ends):
                    load = rows[0 if whole_table_again else start:end]
                    random.Random(k).shuffle(load)
                    batch, start = _batch(load, f"load{k}", complete_run=True, run_rows=len(load)), end
                    if k == 0:
                        detector.register_baseline("s", batch)
                        continue
                    drift = _check(detector, batch)
                    json.dumps(drift.drift_vectors, allow_nan=False, default=str)
                    if drift.drift_detected:
                        found.append((loads, whole_table_again, k, drift.details))
    assert not found, found[:3]


# column name, DuckDB type, the value of row i of a clean load, what an upstream fault makes of it, the finding
FAULTS = {
    "text id without its prefix": ("order_ref", "VARCHAR", lambda i, r: f"ORD-{1000 + i:07d}", lambda v: v[4:], DriftType.SCHEMA),
    "id of another system": ("id", "VARCHAR", lambda i, r: _uuid1(i), lambda v: v.replace("-", ""), DriftType.SCHEMA),
    "timestamp in another spelling": ("created_at", "TIMESTAMP", _at, lambda v: f"{v[8:10]}/{v[5:7]}/{v[:4]}{v[10:]}", DriftType.SCHEMA),
    "id times a million": ("customer_id", "INTEGER", lambda i, r: r.randint(1, 5000), lambda v: v * 1_000_000, DriftType.SCHEMA),
    "year of two digits": ("fiscal_year", "INTEGER", lambda i, r: 2025, lambda v: v - 2000, DriftType.STATISTICAL),
    "month counted in days": ("order_month", "INTEGER", lambda i, r: r.randint(1, 12), lambda v: v * 30, DriftType.STATISTICAL),
    "day first": ("date_key", "INTEGER", lambda i, r: int(_at(i, r).strftime("%Y%m%d")),
                  lambda v: v % 100 * 1_000_000 + v // 100 % 100 * 10_000 + v // 10_000, DriftType.STATISTICAL),
    "seconds sent as milliseconds": ("created_ts", "BIGINT", lambda i, r: int(_at(i, r).timestamp()), lambda v: v * 1000, DriftType.STATISTICAL),
    "month name in another language": ("order_month", "VARCHAR", lambda i, r: "March", lambda v: "Marzo", DriftType.STATISTICAL),
    "file of another feed": ("source_file", "VARCHAR", lambda i, r: "orders_2026-01-05.csv", lambda v: "refunds_2026-01-06.csv", DriftType.STATISTICAL),
    "numbers lost": ("reading", "VARCHAR", lambda i, r: f"{r.gauss(20, 5):.1f}", lambda v: "N/A", DriftType.STATISTICAL),
    "a column of its own infinity": ("ratio", "DOUBLE", lambda i, r: round(r.random(), 3), lambda v: math.inf, DriftType.STATISTICAL),
}


@pytest.mark.parametrize("share", [1.0, 0.25])
@pytest.mark.parametrize("fault", FAULTS)
def test_a_fault_in_such_a_column_is_still_found(fault, share):
    name, dtype, value, broken, finding = FAULTS[fault]
    r = random.Random(fault)
    with duckdb.connect() as con:
        values = _as_sent(con, name, dtype, [value(i, r) for i in range(600)])
    detector = DriftDetector()
    detector.register_baseline("s", _batch(_rows(name, values[:300])))
    later = [broken(v) if r.random() < share else v for v in values[300:]]
    drift = _check(detector, _batch(_rows(name, later, seed=1)))
    assert finding in drift.drift_types and name in drift.affected_columns, drift.details


@pytest.mark.parametrize("name, first", [("order_ref", "ORD-0001234"), ("account_no", "1000301"), ("order_no", 50_001)])
def test_one_copied_or_missing_value_of_a_counter_is_still_found(name, first):
    """BUG-700: ids that count up prove that no row shares one, text or number."""
    def ids(lo, hi):
        if isinstance(first, int):
            return [first + i for i in range(lo, hi)]
        head = first.rstrip("0123456789")
        return [f"{head}{int(first[len(head):]) + i:0{len(first) - len(head)}d}" for i in range(lo, hi)]

    detector = DriftDetector()
    detector.register_baseline("s", _batch(_rows(name, ids(0, 300))))
    later = ids(300, 600)
    assert not _check(detector, _batch(_rows(name, later, seed=1))).drift_detected
    copied = _check(detector, _batch(_rows(name, [*later[:-1], later[0]], seed=1)))
    assert copied.drift_types == [DriftType.DUPLICATE], copied.details
    missing = _check(detector, _batch(_rows(name, [*later[:-1], None], seed=1)))
    assert missing.drift_types == [DriftType.NULL_RATE], missing.details


@pytest.fixture
async def own_database(tmp_path):
    original = (_metadata_db.DATABASE_URL, _metadata_db._engine, _metadata_db._session_factory)
    _metadata_db.DATABASE_URL = f"sqlite+aiosqlite:///{tmp_path / 'uasr.db'}"
    _metadata_db._engine = _metadata_db._session_factory = None
    await init_uasr_db()
    yield
    await _metadata_db._engine.dispose()  # BUG-008: an undisposed aiosqlite engine hangs pytest
    _metadata_db.DATABASE_URL, _metadata_db._engine, _metadata_db._session_factory = original


@pytest.mark.parametrize("odd", [math.nan, math.inf])
async def test_a_load_with_nan_or_infinity_gets_its_answer(odd, own_database):
    """BUG-702, over HTTP as a pipeline calls it: such a load used to end in a 500. The
    values come back as sent, also when a unit fault in the next column is repaired."""
    r = random.Random(7)
    source = f"src_{uuid.uuid4().hex[:8]}"

    def load(factor=1):
        return [{"temp": odd if i % 25 == 0 else round(r.gauss(20, 3), 1), "paid": round(r.gauss(500, 40), 2) * factor}
                for i in range(200)]

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=service.app), base_url="http://uasr") as client:
        async def post(path, rows):
            answer = await client.post(path, headers={"Content-Type": "application/json"},
                                       content=json.dumps({"source_id": source, "rows": rows}))
            assert answer.status_code == 200, answer.text
            return json.loads(answer.content)

        assert (await post("/uasr/baseline", load()))["status"] == "registered"
        clean = load()
        out = await post("/uasr/heal", clean)
        assert out["healed"] is True and repr(out["rows"]) == repr(clean)
        cents = load(100)
        out = await post("/uasr/heal", cents)
        assert [(x["type"], x["column"]) for x in out["repairs"]] == [("rescale", "paid")]
        assert [repr(row["temp"]) for row in out["rows"]] == [repr(row["temp"]) for row in cents]


ODD = {
    "a number no float can hold": [10 ** 400, -10 ** 400, 7],
    "the largest float": [1.7e308, -1.7e308, 1.0],
    "numbers too close to divide": [5e-324, 0.0],
    "NUL characters": ["a\0b\0c1", "\0", "9\0"],
    "asterisks only": ["*" * n for n in range(1, 60)],
    "digits of another script": ["\u0663\u0664", "\u00b2", "7"],
    "nested": [[1], {"a": None}, [math.nan]],
}


@pytest.mark.parametrize("odd", ODD)
def test_odd_values_get_an_answer(odd):
    """BUG-702: a value of no use is still no reason to fail the load, whether the first
    load has it or a later one."""
    r = random.Random(odd)
    numbers = [round(r.gauss(20, 3), 1) for _ in range(120)]
    values = [r.choice(ODD[odd]) for _ in range(120)]
    for first, later in ((values, values), (values, numbers), (numbers, values), (numbers, [*numbers[:-1], values[0]])):
        detector = DriftDetector()
        detector.register_baseline("s", _batch(_rows("x", first)))
        json.dumps(_check(detector, _batch(_rows("x", later, seed=1))).model_dump(mode="json"), default=str)


def test_a_large_first_load_says_which_columns_count_its_rows():
    """BUG-699: one page of a load of 3 million rows holds too few of its order numbers to
    show that they count up, so the pipeline, which has them all, says so."""
    con = duckdb.connect()
    try:
        con.execute("""CREATE TABLE t AS SELECT 700000 + i AS order_no, (i * 7919 % 1000003)::INTEGER AS cents,
                              i::VARCHAR AS text_no, 'A' || i AS code, i * 1000 AS far_apart, NULL::BIGINT AS nothing,
                              (i // 2)::DECIMAL(9,0) AS twice, i::DECIMAL(9,0) AS whole, CASE WHEN i % 3 > 0 THEN i END AS some
                       FROM range(20000) r(i)""")
        healer = RunHealer(con, base_url="http://uasr", auth_headers=dict, pipeline_id="p", run_id="r")
        columns, _ = healer._describe("t")
        assert healer._counters("t", columns) == ["order_no", "text_no", "whole", "some"]
    finally:
        con.close()

    r = random.Random(3)
    def page(lo, hi, bid):
        numbers = [r.randint(lo, hi) for _ in range(500)]
        return _batch([{"order_no": n, "paid": round(r.lognormvariate(3, 0.5), 2)} for n in sorted(set(numbers))], bid)

    detector = DriftDetector()
    base = page(700_000, 3_700_000, "base")
    detector.register_baseline("s", base.model_copy(update={"metadata": {"counters": ["order_no"]}}))
    drift = _check(detector, page(3_700_001, 3_800_000, "next"))
    assert not drift.drift_detected, drift.details
