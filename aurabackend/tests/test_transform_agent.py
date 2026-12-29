"""
TransformAgent async-safety regression test.

TransformAgent._generate_transforms runs under a single uvicorn worker (see
.claude/rules/backend.md "Async safety"). Its LLM call must be offloaded with
asyncio.to_thread so a slow provider round-trip doesn't freeze every
concurrent request.
"""
from __future__ import annotations

import asyncio
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agents.base import AgentContext, AgentStatus
from agents.specialists.transform_agent import TransformAgent


def test_transform_agent_calls_the_llm_off_the_event_loop():
    threads = []

    class _FakeLLM:
        def is_available(self):
            return True

        def generate_json(self, prompt: str):
            threads.append(threading.current_thread())
            return ["SELECT DISTINCT * FROM raw_data;"]

    agent = TransformAgent()
    agent._llm = _FakeLLM()
    ctx = AgentContext(
        user_prompt="dedupe the customers table",
        task_description="dedupe the customers table",
        schema_context={},
    )

    result = asyncio.run(agent.execute(ctx))

    assert result.status == AgentStatus.SUCCESS
    assert result.output.get("transforms") == ["SELECT DISTINCT * FROM raw_data;"]
    assert threads and threading.current_thread() not in threads


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
