"""BUG-726: requests that come first together, on a database without tables, all get an answer."""
import asyncio

import pytest
from sqlalchemy import text

from api_gateway import persistence
from shared import audit_ledger


@pytest.mark.parametrize("module, setting", [(persistence, "GATEWAY_DATABASE_URL"),
                                             (audit_ledger, "AURA_LEDGER_DATABASE_URL")])
async def test_requests_that_come_first_together_all_find_their_tables(module, setting, tmp_path, monkeypatch):
    monkeypatch.setenv(setting, f"sqlite+aiosqlite:///{(tmp_path / 'fresh.db').as_posix()}")
    monkeypatch.setattr(module, "_engine", None)
    monkeypatch.setattr(module, "_session_factory", None)
    monkeypatch.setattr(module, "_schema_initialized", False)

    async def request():
        async with module.session_scope() as session:
            await session.execute(text("SELECT 1"))

    try:
        await asyncio.gather(*(request() for _ in range(8)))
    finally:
        await module.close_database()
