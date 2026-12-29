"""BUG-733: what a second process gets from the running gateway.

On Linux it was a copy of the gateway: its objects and its locks as they were at that moment, without its
threads. Whatever needed one of those threads waited for it, and in the audit process that was forever."""
from __future__ import annotations

import asyncio
import gc
import importlib.util
import logging
import os
import pickle
import signal
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agents import dpc_verifier
from counterfactual_service import audit_worker
from counterfactual_service import main as m
from counterfactual_service.schemas import CounterfactualQuery
from shared import audit_log

forks = pytest.mark.skipif(not dpc_verifier._CAN_FORK, reason="only Linux checks an answer in a forked process")


@forks
def test_a_forked_child_does_not_close_a_connection_that_the_gateway_dropped():
    class Dropped:
        """In a circle of references, so that only the garbage collector can remove it."""

    gc.collect()
    gc.disable()
    try:
        dropped = Dropped()
        dropped.itself = dropped
        dropped.db = duckdb.connect(config={"threads": 4})
        dropped.db.execute("SELECT sum(i) FROM range(5000000) AS t(i)").fetchall()
        del dropped
        assert dpc_verifier._run_in_capped_child(lambda: gc.collect() >= 0, 20) is True
    finally:
        gc.enable()
        gc.collect()


@forks
def test_a_process_forked_while_a_request_is_logged_does_not_stop_the_log(tmp_path, monkeypatch):
    sync, forked = os.fsync, []

    def sync_and_fork(fd):
        if not forked:
            forked.append(os.fork())
            if forked[0] == 0:
                time.sleep(60)
                os._exit(0)
        sync(fd)

    monkeypatch.setattr(audit_log, "AUDIT_ENABLED", True)
    monkeypatch.setattr(audit_log.os, "fsync", sync_and_fork)
    writer = audit_log._AuditWriter(tmp_path, "gateway")
    try:
        writer.append("request", {"path": "/one"})
        second = threading.Thread(target=writer.append, args=("request", {"path": "/two"}), daemon=True)
        second.start()
        second.join(10)
        assert not second.is_alive()
    finally:
        os.kill(forked[0], signal.SIGKILL)
        os.waitpid(forked[0], 0)


@forks
def test_the_visitor_learns_of_a_closed_connection_while_an_answer_is_checked(tmp_path):
    """BUG-737: the child had it open, too, so the proxy in front sent the next request into it."""
    running, go_on = tmp_path / "running", tmp_path / "go on"

    def check():
        running.touch()
        while not go_on.exists():
            time.sleep(0.01)
        return "checked"

    gateway, visitor = socket.socketpair()
    visitor.settimeout(5)
    with ThreadPoolExecutor(max_workers=1) as other:
        answer = other.submit(dpc_verifier._run_in_capped_child, check, 60)
        try:
            while not running.exists() and not answer.done():
                time.sleep(0.01)
            gateway.close()
            assert visitor.recv(1) == b""
        finally:
            go_on.touch()
        assert answer.result() == "checked"


def test_the_visitor_learns_of_a_closed_connection_while_an_audit_process_lives(monkeypatch):
    """BUG-737: on the live site single requests got no answer after the first audit since a start."""
    monkeypatch.setattr(audit_worker, "_POOL", None)
    monkeypatch.setenv("AUDIT_POOL_WORKERS", "1")
    gateway, visitor = socket.socketpair()
    visitor.settimeout(5)
    pool = audit_worker.get_audit_pool()
    try:
        assert pool.submit(os.getpid).result(timeout=240) != os.getpid()
        gateway.close()
        assert visitor.recv(1) == b""
    finally:
        pool.shutdown(cancel_futures=True)


def _what_it_got() -> dict:
    import counterfactual_service.main  # noqa: F401  -- as every audit does; it sets up the logging of a service

    return {"pid": os.getpid(), "copied": hasattr(audit_worker, "only_in_the_gateway"),
            "log": [type(handler).__name__ for handler in logging.getLogger().handlers]}


def test_the_audit_process_is_no_copy_and_does_not_write_to_the_gateways_log_file(tmp_path, monkeypatch):
    monkeypatch.setattr(audit_worker, "_POOL", None)
    monkeypatch.setattr(audit_worker, "only_in_the_gateway", True, raising=False)
    monkeypatch.setenv("AUDIT_POOL_WORKERS", "1")
    monkeypatch.setenv("LOG_FILE", str(tmp_path / "gateway.log"))
    pool = audit_worker.get_audit_pool()
    try:
        got = pool.submit(_what_it_got).result(timeout=240)
    finally:
        pool.shutdown(cancel_futures=True)

    assert got.pop("pid") != os.getpid()
    assert got == {"copied": False, "log": ["StreamHandler"]}
    assert not (tmp_path / "gateway.log").exists()


class _OtherProcess(ThreadPoolExecutor):
    """Stands for the audit process: what goes there and back is sent as bytes."""

    def __init__(self):
        super().__init__(max_workers=1)
        self.ran = []

    def submit(self, fn, *args):
        self.ran.append(fn.__name__)
        sent = pickle.dumps((fn, args))

        def run():
            there, arguments = pickle.loads(sent)
            return pickle.dumps(there(*arguments))

        done = super().submit(run)
        answer = type(done)()
        done.add_done_callback(lambda d: answer.set_exception(d.exception()) if d.exception()
                               else answer.set_result(pickle.loads(d.result())))
        return answer


def test_a_query_from_the_counterfactuals_screen_is_not_computed_in_the_gateway(monkeypatch):
    """The gateway's own audit left it with threads and a lock that the next audit process had without the
    threads: two of that audit's three methods ran out of time and were missing in the signed certificate."""
    seen = []

    async def engine(query, df, critic_timeout, tenant):
        seen.append((query.dataset.source_id, df["x"].tolist(), critic_timeout, tenant))
        return SimpleNamespace(rendered={}, model_dump=lambda mode: {"audit_record_hash": "ab" * 32})

    monkeypatch.setattr("counterfactual_service.engine.run_job", engine)
    monkeypatch.setattr("counterfactual_service.renderers.render", lambda artifact, audience: {})
    other = _OtherProcess()
    monkeypatch.setattr(m, "get_audit_pool", lambda: other)
    monkeypatch.setitem(m._datasets, "mine", pd.DataFrame({"x": [1, 0], "y": [3.0, 4.0]}))
    query = CounterfactualQuery.model_validate({
        "question": "q", "treatment": {"column": "x", "actual": 1.0, "counterfactual": 0.0},
        "outcome": {"column": "y", "agg": "sum", "window": ["2025-01-01", "2025-12-31"]},
        "dag": {"edges": [["x", "y"]]}, "dataset": {"source_id": "mine"}, "audience": "operator"})
    job_id = m._new_job("ca", "acme")

    asyncio.run(m._run_async(job_id, query))

    job = m._jobs.pop(job_id)
    assert (job["state"], job["error"]) == ("succeeded", None)
    assert job["artifact"] == {"audit_record_hash": "ab" * 32}
    assert other.ran == ["run_query_subprocess"]
    assert seen == [("mine", [1, 0], 8.0, "acme")]


@pytest.mark.skipif(importlib.util.find_spec("dowhy") is None, reason="the causal packages are not installed")
def test_the_gateway_starts_without_the_statistics_libraries():
    """They were half of its memory, on a server where the audit process needs that memory."""
    code = ("import sys, api_gateway.main; "
            "print(sorted({'dowhy', 'econml', 'sklearn', 'statsmodels', 'matplotlib'} & set(sys.modules)))")
    done = subprocess.run([sys.executable, "-c", code], cwd=Path(audit_worker.__file__).parents[1],
                          capture_output=True, text=True, timeout=300)
    assert done.stdout.splitlines()[-1:] == ["[]"], done.stderr[-2000:]
