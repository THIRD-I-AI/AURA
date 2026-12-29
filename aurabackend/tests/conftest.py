"""
AURA Test Configuration
========================
Shared fixtures and path setup for all test modules.
"""

import atexit as _atexit
import os
import shutil as _shutil
import sys
import tempfile as _tempfile

# Force matplotlib's headless backend before any test imports DoWhy/matplotlib.
# DoWhy's refuters call plt.show(), which opens a blocking GUI window on a dev
# machine with a display and hangs the suite (CI is headless so it never hit
# this). Must run at conftest import, before test modules are collected.
os.environ.setdefault("MPLBACKEND", "Agg")

# The databases and signing keys of this test process, in a folder of its own: CI runs several processes at once
# (BUG-686), and two that create the same file for the first time disturb each other. New for every run, because
# create_all never alters a table that an earlier run left behind, and outside the repository, so that no test writes
# to data/. A value that the caller has set stays (CI pointing at Postgres, say).
_test_state = _tempfile.mkdtemp(prefix="aura_tests_").replace(os.sep, "/")
_atexit.register(_shutil.rmtree, _test_state, ignore_errors=True)
for _name, _value in (
    ("GATEWAY_DATABASE_URL", f"sqlite+aiosqlite:///{_test_state}/gateway.db"),
    ("AURA_LEDGER_DATABASE_URL", f"sqlite+aiosqlite:///{_test_state}/ledger.db"),
    ("METADATA_DATABASE_URL", f"sqlite+aiosqlite:///{_test_state}/metadata.db"),
    ("AURA_SIGNING_KEY_DIR", f"{_test_state}/keys"),
):
    if "/aura_tests_" in os.environ.get(_name, "/aura_tests_"):  # unset, or set by the test process that started this one
        os.environ[_name] = _value

import pytest

# Add aurabackend to sys.path so tests can import modules directly
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture(autouse=True)
def _reset_storage_backend_singleton():
    """S45: the storage backend is a process-wide singleton cached by kind and
    reads AURA_UPLOADS_ROOT at construction. Tests that monkeypatch the root or
    AURA_STORAGE_BACKEND would otherwise leak a stale backend into later tests
    (e.g. test_e2e_chat reading an earlier test's tmp dir). Reset around every
    test so each re-reads its own environment."""
    try:
        from shared.storage import reset_storage_backend
        reset_storage_backend()
    except Exception:
        pass
    yield
    try:
        from shared.storage import reset_storage_backend
        reset_storage_backend()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _reset_rate_limit_counters():
    """Rate-limit windows are per-IP but process-global, and every TestClient
    request in the suite reports the same client host. The credential
    endpoints have a deliberately tight bucket (10/60s), so without this reset
    the 11th /auth/* call anywhere in a run 429s an unrelated test — which is
    exactly how test_auth's 422 assertion started failing only under the full
    gate and never in isolation."""
    try:
        from shared.rate_limit import InMemoryBackend
        InMemoryBackend.reset_all()
    except Exception:
        pass
    yield


@pytest.fixture
def uasr_db(tmp_path, monkeypatch):
    """UASR's database, with its tables, in a temporary file: what a test needs that calls the service's handlers
    without the startup that creates them (registering a baseline ends the approvals given for the old one)."""
    import asyncio

    from sqlalchemy import create_engine

    import metadata_store.db as metadata_db
    from uasr import models  # noqa: F401  (registers the tables)

    path = tmp_path / "uasr.db"
    tables = create_engine(f"sqlite:///{path}")
    metadata_db.Base.metadata.create_all(tables)
    tables.dispose()
    monkeypatch.setattr(metadata_db, "DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    monkeypatch.setattr(metadata_db, "_engine", None)
    monkeypatch.setattr(metadata_db, "_session_factory", None)
    yield
    if metadata_db._engine is not None:  # BUG-008: a connection left open keeps its thread, and pytest hangs at exit
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(metadata_db._engine.dispose())
        finally:
            loop.close()


@pytest.fixture(autouse=True)
def _pipeline_heal_passthrough(request, monkeypatch):
    """ADR-002 phase 2b: a batch pipeline or ETL run heals every source through UASR and
    fails closed when UASR is absent. Only a test marked ``uasr_unreachable`` -- one
    whose run has no UASR to reach and is about loading, steps or sinks, not healing --
    gets its sources passed through unhealed. Every other test runs the real heal step:
    an unmarked pipeline test with no UASR fails closed, as production would, instead
    of the heal step being silently skipped for the whole suite. The real heal step is
    exercised against the real /uasr handlers by tests/test_heal_phase2b_batch.py
    (DuckDB source and sink, joins, ETL and the inbound-hook trigger)."""
    if not request.node.get_closest_marker("uasr_unreachable"):
        yield
        return
    from pipeline import heal
    from pipeline.models import SourceHealSummary

    async def _passthrough(self, table, source):
        summary = SourceHealSummary(source=source, source_id=self.source_id(source), mode="not_healed_in_tests")
        self.sources.append(summary)
        return summary

    monkeypatch.setattr(heal.RunHealer, "heal_table", _passthrough)
    yield


def pytest_sessionfinish(session, exitstatus):
    """Shut down joblib/loky's reusable process pool explicitly.

    Root-caused via a thread-dump probe: after "1791 passed" the interpreter
    sometimes hangs in threading._shutdown joining loky's NON-DAEMON
    ExecutorManagerThread (spawned by sklearn/econml n_jobs work; loky's own
    atexit hook loses a race under load — the cause of the pre-push gate's
    exit-hang). Killing the pool here removes the thread before exit.
    """
    try:
        from joblib.externals.loky import get_reusable_executor
        get_reusable_executor().shutdown(kill_workers=True)
    except Exception:
        pass

    # Second source of the same hang: aiosqlite runs every connection on a
    # NON-DAEMON worker thread, so an engine still holding a pool at exit
    # blocks threading._shutdown forever. A py-spy dump of a stuck run showed
    # MainThread parked in _shutdown behind several
    # aiosqlite._connection_worker_thread entries: the suite printed
    # "2050 passed" and then never exited, which the pre-push hook sees as a
    # hung push with no error to show for it.
    #
    # Tests rebind these module-level engines (nulling the global for a fresh
    # one per event loop), orphaning the previous pool instead of closing it.
    # Reproduces standalone: tests/test_dashboards_persistence.py passes in
    # ~1s and then hangs at exit.
    #
    # dispose() must be awaited on a live loop — SQLAlchemy's async close needs
    # greenlet context, and calling sync_engine.dispose() here raises
    # MissingGreenlet. The loops these engines were bound to are already gone,
    # so a throwaway loop drives the close.
    import asyncio as _asyncio
    import sys as _sys
    for _name in ("api_gateway.persistence", "shared.audit_ledger", "metadata_store.db"):
        _module = _sys.modules.get(_name)
        _engine = getattr(_module, "_engine", None) if _module else None
        if _engine is None:
            continue
        try:
            _loop = _asyncio.new_event_loop()
            try:
                _loop.run_until_complete(_engine.dispose())
            finally:
                _loop.close()
            _module._engine = None
        except Exception:
            pass

    # Third source (BUG-164): the two disposals above only reach the three
    # named module-level engines. Any other aiosqlite connection still alive
    # here -- a checked-out pooled connection dispose() cannot close, or an
    # engine orphaned when a test re-pointed a global (e.g. the audit ledger's)
    # at its own tmp_path database -- keeps a NON-DAEMON worker thread parked
    # in queue.get() and hangs threading._shutdown after "N passed". The set of
    # leakers varies with test order/GC timing, which is why the hang was
    # intermittent. The session is over, so stop every survivor:
    # Connection.stop() is aiosqlite's public synchronous close-and-stop.
    import gc as _gc
    try:
        from aiosqlite.core import Connection as _AioConnection
    except Exception:
        return
    for _obj in _gc.get_objects():
        try:
            if isinstance(_obj, _AioConnection) and _obj._thread.is_alive():
                _obj.stop()
        except Exception:
            pass
