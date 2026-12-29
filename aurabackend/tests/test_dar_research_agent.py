"""
DARResearchAgent async-safety regression test.

DARResearchAgent._call_llm_json is the scoring/formulate call on the headless
DAR anomaly/trend research path and runs under a single uvicorn worker (see
.claude/rules/backend.md "Async safety"). Its LLM call must be offloaded with
asyncio.to_thread so a slow provider call doesn't freeze every concurrent
request.
"""
from __future__ import annotations

import asyncio
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agents.base import AgentContext, AgentStatus
from agents.specialists.dar_research_agent import DARResearchAgent


def test_dar_research_agent_calls_the_llm_off_the_event_loop():
    threads = []

    class _FakeLLM:
        def is_available(self):
            return True

        def generate_json(self, prompt: str):
            threads.append(threading.current_thread())
            return {
                "finding_type": "trend",
                "summary": "Steady growth quarter over quarter.",
                "score": 0.4,
                "is_anomaly": False,
            }

    agent = DARResearchAgent()
    agent.llm = _FakeLLM()
    ctx = AgentContext(
        user_prompt="score this finding",
        task_description="score a DAR finding",
        schema_context={},
        metadata={
            "dar_mode": "score",
            "question": "Is revenue trending up?",
            "sql": 'SELECT * FROM "sales" LIMIT 100',
            "rows": [{"date": "2026-08-29", "revenue": 30000}],
        },
    )

    result = asyncio.run(agent.execute(ctx))

    assert result.status == AgentStatus.SUCCESS
    assert result.output.get("finding_type") == "trend"
    assert result.output.get("score") == 0.4
    assert threads and threading.current_thread() not in threads


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
