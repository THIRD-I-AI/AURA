"""
IntentAgent async-safety regression test.

IntentAgent._run is on the hot path of every chat message and runs under a
single uvicorn worker (see .claude/rules/backend.md "Async safety"). Its LLM
call must be offloaded with asyncio.to_thread so a slow classifier call
doesn't freeze every concurrent request.
"""
from __future__ import annotations

import asyncio
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agents.base import AgentContext, AgentStatus
from agents.specialists.intent_agent import IntentAgent


def test_intent_agent_calls_the_llm_off_the_event_loop():
    threads = []

    class _FakeLLM:
        def generate_json(self, prompt: str):
            threads.append(threading.current_thread())
            return {"intent": "sql", "message": ""}

    agent = IntentAgent()
    agent.llm = _FakeLLM()
    ctx = AgentContext(
        user_prompt="top products by revenue",
        task_description="classify intent",
        schema_context={},
    )

    result = asyncio.run(agent.execute(ctx))

    assert result.status == AgentStatus.SUCCESS
    assert result.output.get("intent") == "sql"
    assert threads and threading.current_thread() not in threads


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
