"""BUG-423: the system health report is reachable under /api/v1, where the proxy routes."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace


def test_system_health_is_registered_under_the_api_prefix():
    from api_gateway.main import app

    paths = {r.path for r in app.routes}
    assert "/api/v1/system/health" in paths
    assert "/system/health" in paths


def test_the_report_asks_every_question_at_once(monkeypatch):
    """BUG-642: a stopped UASR was waited for twice in a row, close to the page's 5 s limit."""
    from api_gateway import main

    asked: set[str] = set()
    both_asked = asyncio.Event()

    class Client:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def get(self, url, **_):
            asked.add(url.rsplit("/", 1)[-1])
            if asked >= {"health", "metrics"}:
                both_asked.set()
            await asyncio.wait_for(both_asked.wait(), 1)
            return SimpleNamespace(status_code=200, json=lambda: {"hu_score": 0.5})

    monkeypatch.setattr(main.httpx, "AsyncClient", Client)
    report = asyncio.run(main.system_health())
    assert report["services"]["uasr"] == {"status": "healthy"}
    assert report["hu_score"] == 0.5
