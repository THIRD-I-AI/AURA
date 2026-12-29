"""Nothing of a deleted upload is left on the server.

BUG-450 and BUG-461 each removed a copy that outlived its file, and BUG-745 a third. So this test does not name
the places: it looks for a value from the file in every table and every folder."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, Request
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

import metadata_store.db as metadata_db
import metadata_store.models  # noqa: F401 -- registers its tables
from api_gateway import persistence
from api_gateway.routers import files, workspaces
from shared import tasks
from shared.storage import reset_storage_backend

_SOMEBODY = "Quillfeather"


@pytest.fixture
async def server(tmp_path, monkeypatch):
    """The upload routes for one account, with databases and a folder of their own."""
    monkeypatch.setenv("AURA_UPLOADS_ROOT", str(tmp_path / "uploads"))
    monkeypatch.setattr(workspaces, "_UPLOADS_ROOT", str(tmp_path / "uploads"))  # read once, at its import
    monkeypatch.setenv("AURA_LLM_PROVIDER", "none")  # never ask an AI for column names
    reset_storage_backend()
    engines = {}
    for name, base in (("gateway", persistence.Base), ("metadata", metadata_db.Base)):
        engines[name] = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / f'{name}.db').as_posix()}")
        async with engines[name].begin() as conn:
            await conn.run_sync(base.metadata.create_all)
    for module, name in ((persistence, "gateway"), (metadata_db, "metadata")):
        monkeypatch.setattr(module, "_engine", engines[name])
        monkeypatch.setattr(module, "_session_factory",
                            sessionmaker(engines[name], class_=AsyncSession, expire_on_commit=False))
    app = FastAPI()
    app.include_router(files.router)

    @app.middleware("http")
    async def signed_in(request: Request, call_next):
        request.state.user = {"sub": "ann", "org_id": "acme"}
        return await call_next(request)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield SimpleNamespace(client=client, engines=engines, uploads=tmp_path / "uploads")
    for engine in engines.values():
        await engine.dispose()
    reset_storage_backend()


async def _places(server, value: str) -> list:
    """Every table and file that holds ``value``."""
    loop = asyncio.get_running_loop()
    await asyncio.gather(*(task for task in list(tasks._background_tasks) if task.get_loop() is loop))
    found = [path.name for path in server.uploads.rglob("*") if path.is_file() and value.encode() in path.read_bytes()]
    for engine in server.engines.values():
        async with engine.connect() as conn:
            for table in await conn.run_sync(lambda c: inspect(c).get_table_names()):
                rows = (await conn.execute(text(f'SELECT * FROM "{table}"'))).fetchall()
                if any(value in str(tuple(row)) for row in rows):
                    found.append(table)
    return sorted(found)


async def test_nothing_of_a_deleted_file_is_left(server):
    content = f"customer,amount\n{_SOMEBODY},12.5\nPettigrew,8\n"
    uploaded = await server.client.post("/upload", files={"file": ("customers.csv", content, "text/csv")})
    assert uploaded.status_code == 200, uploaded.text
    assert {"customers.csv", "customers.csv.json", "dataset_profiles"} <= set(await _places(server, _SOMEBODY))

    deleted = await server.client.delete("/files/customers.csv")

    assert deleted.json()["status"] == "success", deleted.text
    assert await _places(server, _SOMEBODY) == []
    assert not list(server.uploads.rglob("*.parquet"))  # a compressed copy, in which the search sees nothing
