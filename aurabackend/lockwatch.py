"""Throwaway: after every test, is one of this process's databases still locked? OLD_CLOSE=1 closes as before BUG-736."""
import os
import sqlite3
import time

import pytest

NAMES = ("AURA_LEDGER_DATABASE_URL", "GATEWAY_DATABASE_URL", "METADATA_DATABASE_URL")
state = {}


def say(text):
    with open(f"lockwatch_{os.environ.get('PYTEST_XDIST_WORKER', 'main')}.txt", "a") as out:
        out.write(f"{time.strftime('%H:%M:%S')} {text}\n")


def pytest_configure(config):
    if os.environ.get("OLD_CLOSE") == "1":
        import shared.sqlite_connection as c
        c.SQLiteConnection.close = lambda self: sqlite3.Connection.close(self)


def locked(name):
    path = os.environ.get(name, "").rpartition("///")[2]
    if not path or not os.path.exists(path):
        return False
    other = sqlite3.connect(path, timeout=0)
    try:
        other.execute("BEGIN EXCLUSIVE")
        other.execute("ROLLBACK")
        return False
    except sqlite3.OperationalError as exc:
        return str(exc)
    finally:
        other.close()


@pytest.hookimpl(trylast=True)
def pytest_runtest_logfinish(nodeid, location):
    if not os.environ.get("PYTEST_XDIST_WORKER"):
        return
    file = nodeid.split("::")[0]
    if state.get("file") != file:
        state["file"] = file
        say(f"FILE {file}")
    for name in NAMES:
        now = locked(name)
        if now != state.get(name, False):
            say(f"{'LOCKED' if now else 'free again'} {name} after {nodeid} {now or ''}")
            state[name] = now
