"""What the gateway does of its own accord after a start (BUG-738, BUG-739)."""
from __future__ import annotations

import asyncio
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api_gateway import main
from evolution.engine import EvolutionEngine


@pytest.mark.parametrize("switched_off, started", [(frozenset(), 1), (frozenset({"evolution"}), 0)])
def test_the_evolution_loop_is_switched_off_with_its_family(monkeypatch, switched_off, started):
    starts = []
    monkeypatch.setattr(EvolutionEngine, "start", lambda engine: starts.append(engine))
    monkeypatch.setattr(main, "_DISABLED_ROUTERS", switched_off)

    main._start_evolution_engine()

    assert len(starts) == started


class _Session:
    def __init__(self):
        self.added = []

    def add(self, row):
        self.added.append(row)

    async def commit(self):
        pass


def test_the_evolution_loop_stores_no_healing_score(monkeypatch):
    """Healing happens in another process. The score came from a tracker in this one, which had seen nothing: every hour
    the history got a line that said that nothing was ever repaired."""
    session = _Session()

    async def one_session():
        yield session

    async def nothing(*_):
        pass

    monkeypatch.setattr("evolution.engine.get_session", one_session)
    for step in ("_analyse_failures", "_analyse_slow_patterns", "_promote_validated_proposals"):
        monkeypatch.setattr(EvolutionEngine, step, nothing)

    asyncio.run(EvolutionEngine()._run_cycle())

    assert session.added == []


def test_the_ai_provider_is_chosen_beside_the_requests(monkeypatch):
    chosen_in = []
    monkeypatch.setattr("shared.llm_provider.get_llm", lambda: chosen_in.append(threading.current_thread()))

    asyncio.run(main._choose_ai_provider())

    assert len(chosen_in) == 1 and chosen_in[0] is not threading.current_thread()


def test_an_unknown_ai_provider_does_not_stop_the_start(monkeypatch, caplog):
    monkeypatch.setenv("AURA_LLM_PROVIDER", "grok")

    asyncio.run(main._choose_ai_provider())

    assert "Unknown LLM provider: 'grok'" in caplog.text
