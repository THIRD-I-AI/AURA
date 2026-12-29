"""BUG-736: a request that is cancelled while it reads lets go of the database."""
import asyncio
import sqlite3

import aiosqlite
import pytest

from shared import audit_ledger
from shared.sqlite_connection import connect_args


def _append(subject):
    return audit_ledger.append_audit(tenant_id="acme", kind="k", subject_id=subject, subject_type="s", preparer_id="p",
                                     cert_hash=subject, input_fingerprint="f")


@pytest.fixture
async def ledger_file(tmp_path, monkeypatch):
    monkeypatch.setenv("AURA_LEDGER_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'ledger.db'}")
    for name, value in (("_engine", None), ("_session_factory", None), ("_schema_initialized", False)):
        monkeypatch.setattr(audit_ledger, name, value)
    yield tmp_path / "ledger.db"
    await audit_ledger.close_database()


async def test_a_cancelled_append_does_not_lock_the_ledger(ledger_file, monkeypatch):
    """The closed connection kept its read lock until the garbage collector came by. The gateway and UASR share this
    file, so the writes of both failed for minutes."""
    await _append("first")  # so that the read finds a row, and is not at its end
    execute = aiosqlite.Cursor.execute

    async def cancelled_while_it_reads(cursor, sql, *parameters):
        if sql.startswith("SELECT"):
            asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)
        return await execute(cursor, sql, *parameters)

    with monkeypatch.context() as patch:
        patch.setattr(aiosqlite.Cursor, "execute", cancelled_while_it_reads)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.create_task(_append("cancelled"))

    other = sqlite3.connect(ledger_file, timeout=0)
    other.execute("CREATE TABLE written (x)")
    other.close()
    assert (await _append("second")).seq == 2


def test_postgresql_is_opened_as_before():
    assert connect_args("postgresql+asyncpg://aura@db/aura") == {}
