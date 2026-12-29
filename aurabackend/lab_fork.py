"""Experiment for BUG-733: how often does a forked child of a gateway-like process hang, and where?"""
import faulthandler
import gc
import os
import re
import resource
import statistics
import subprocess
import sys
import threading
import time

mode = set(sys.argv[1].split("-"))
SECONDS = 200
dump_path = f"/tmp/dump_{os.getpid()}.txt"
dump = open(dump_path, "a+", buffering=1)
in_child = {"yes": False}


def watch():
    in_child["yes"] = True
    faulthandler.dump_traceback_later(2, file=dump, exit=False)


os.register_at_fork(after_in_child=watch)  # registered first, so that it runs before everybody else's

if "spawn" in mode:
    for what in ("pass", "import pandas", "import pandas as pd; pd.DataFrame({'a': [1, 2]})['a'].astype('str').str.len().max()",
                 "import counterfactual_service.audit_worker"):
        times = []
        for _ in range(6):
            t = time.monotonic()
            subprocess.run([sys.executable, "-c", what], check=True, stderr=subprocess.DEVNULL)
            times.append(time.monotonic() - t)
        print(f"{what[:60]:60} first {times[0]:.2f} s, then {statistics.median(times[1:]):.2f} s, "
              f"largest child {resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024} MB")
    sys.exit()

if "nootel" in mode:
    sys.modules["opentelemetry.exporter.otlp.proto.http.trace_exporter"] = None  # create_service then leaves tracing out

if "fix" in mode:
    import shared.forking  # noqa: E402,F401

import duckdb  # noqa: E402
import pandas as pd  # noqa: E402

import api_gateway.main  # noqa: E402,F401  the real gateway, with all its modules
from agents import dpc_verifier  # noqa: E402

print("python", sys.version.split()[0], "threads after import:", threading.active_count(),
      "native:", len(os.listdir("/proc/self/task")), "RSS MB:", int(open("/proc/self/statm").read().split()[1]) * 4 // 1024)
stop = threading.Event()


def queries():
    while not stop.is_set():
        con = duckdb.connect()
        con.execute("SELECT i % 7, COUNT(*) FROM range(300000) t(i) GROUP BY 1").fetchall()
        con.close()


def sqlite():
    import asyncio

    import aiosqlite

    async def main():
        while not stop.is_set():
            async with aiosqlite.connect(":memory:") as db:
                await db.execute("SELECT 1")
    asyncio.run(main())


def strings():
    import logging
    df = pd.DataFrame({"a": range(2000)})
    while not stop.is_set():
        df["a"].astype("str").str.len().max()
        logging.getLogger("lab").debug("x")


class Cycle:
    pass


def garbage():
    """What a request leaves behind: a DuckDB connection in a reference cycle, for the collector to find some time."""
    c = Cycle()
    c.me = c
    c.con = duckdb.connect()
    c.con.execute("SELECT i % 7, COUNT(*) FROM range(300000) t(i) GROUP BY 1").fetchall()


def answer(n):
    return n + 1


if "threads" in mode:
    for f in (queries, sqlite, strings):
        threading.Thread(target=f, daemon=True).start()

df = pd.DataFrame({"a": [1, 2]})
took, hangs, forks, wrong = [], 0, 0, {}
began = time.monotonic()
while time.monotonic() - began < SECONDS and hangs < 12:
    if "garbage" in mode:
        garbage()
        garbage()
    if "gcoff" in mode:
        gc.disable()
    t = time.monotonic()
    forks += 1
    try:
        if "pool" in mode:
            from concurrent.futures import ProcessPoolExecutor
            pool = ProcessPoolExecutor(max_workers=1)
            try:
                assert pool.submit(answer, 1).result(timeout=6) == 2
            finally:
                for p in list((pool._processes or {}).values()):
                    p.kill()
                pool.shutdown(wait=False, cancel_futures=True)
        else:
            assert dpc_verifier.safe_eval_pandas('df["a"].astype("str").str.len().max()', df, 5.0) == 1
        took.append(time.monotonic() - t)
    except TimeoutError:
        hangs += 1
        print(f"HANG at fork {forks}, {time.monotonic() - began:.0f} s in", flush=True)
    except Exception as exc:
        wrong[f"{type(exc).__name__}: {exc}"[:200]] = wrong.get(f"{type(exc).__name__}: {exc}"[:200], 0) + 1
    finally:
        if "gcoff" in mode:
            gc.enable()
stop.set()
took.sort()
print(f"RESULT {sys.argv[1]}: {forks} forks, {hangs} hangs, other errors {wrong}; "
      f"median {statistics.median(took) * 1000:.0f} ms, 95% {took[int(len(took) * .95)] * 1000:.0f} ms, longest {took[-1] * 1000:.0f} ms")
dump.flush()
text = open(dump_path).read()
seen = set()
for block in re.split(r"(?=Timeout \()", text):
    where = re.sub(r"0x[0-9a-f]+", "0x", block)
    if where.strip() and where not in seen and len(seen) < 6:
        seen.add(where)
        print("---- a child that was still there after 2 seconds:")
        print(block[:6000])
print("different stacks:", len(seen))
os._exit(0)
