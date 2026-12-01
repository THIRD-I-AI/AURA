"""UASR depends on no external AI.

A partner's data must never become a request to an AI service: not its rows, and not the names of its columns or
statistics of how they moved, which is what the diagnosis step used to be able to send when a provider key was set.
So UASR has no path to a model provider at all, and these tests fail the build if one appears:

* no module of ``uasr/`` or of the client SDK imports a model provider's package or the platform's provider layer
  (``shared.llm_provider``), at the top of the file or inside a function;
* none names the host of a hosted AI API;
* the two agents of the recovery loop are given no model handle, and every kind of drift runs through diagnosis and
  shim generation with the provider layer rigged to fail if anything asks it for a provider.
"""
from __future__ import annotations

import ast
import asyncio
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from agents.base import AgentContext  # noqa: E402
from uasr.actuator_agent import SynthesisActuatorAgent  # noqa: E402
from uasr.models import DriftDetectionResult, DriftType  # noqa: E402
from uasr.reflector_agent import DiagnosticReflectorAgent  # noqa: E402

REPO = BACKEND.parent
SCANNED = [*sorted((BACKEND / "uasr").rglob("*.py")), *sorted((REPO / "uasr_sdk" / "src").rglob("*.py"))]
PROVIDER_PACKAGES = {
    "openai", "anthropic", "groq", "ollama", "cohere", "mistralai", "litellm", "langchain", "langchain_core",
    "langchain_openai", "langchain_community", "langgraph", "google.generativeai", "google.genai", "vertexai",
    "transformers", "huggingface_hub", "together", "replicate", "shared.llm_provider",
}
HOSTED_AI_HOSTS = (
    "generativelanguage.googleapis.com", "aiplatform.googleapis.com", "api.openai.com", "api.groq.com",
    "api.anthropic.com", "openrouter.ai", "api.cohere", "api.mistral.ai", "api.together.xyz", "api.replicate.com",
)


def _imported_modules(path: Path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            yield node.module
            for alias in node.names:  # `from shared import llm_provider`
                yield f"{node.module}.{alias.name}"


def test_there_is_something_to_scan():
    assert len(SCANNED) > 20 and any(p.name == "actuator_agent.py" for p in SCANNED)


@pytest.mark.parametrize("path", SCANNED, ids=lambda p: str(p.relative_to(REPO)))
def test_no_module_imports_a_model_provider(path):
    bad = sorted({m for m in _imported_modules(path)
                  if any(m == p or m.startswith(p + ".") for p in PROVIDER_PACKAGES)})
    assert not bad, f"{path.relative_to(REPO)} imports {bad}: UASR depends on no external AI"


@pytest.mark.parametrize("path", SCANNED, ids=lambda p: str(p.relative_to(REPO)))
def test_no_module_names_a_hosted_ai_api(path):
    text = path.read_text(encoding="utf-8").lower()
    bad = [h for h in HOSTED_AI_HOSTS if h in text]
    assert not bad, f"{path.relative_to(REPO)} names {bad}: UASR depends on no external AI"


def test_the_recovery_loop_agents_are_given_no_model_handle(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("UASR asked the provider layer for a model")

    monkeypatch.setattr("shared.llm_provider.get_llm", boom)
    for agent in (SynthesisActuatorAgent(), DiagnosticReflectorAgent()):
        assert agent.llm is None and agent._llm is None and agent.uses_llm is False


@pytest.mark.parametrize("drift_type", list(DriftType))
def test_every_kind_of_drift_is_diagnosed_and_given_a_shim_without_asking_for_a_model(drift_type, monkeypatch):
    asked = []

    def boom(*args, **kwargs):
        asked.append(drift_type)
        raise AssertionError("UASR asked the provider layer for a model")

    monkeypatch.setattr("shared.llm_provider.get_llm", boom)
    drift = DriftDetectionResult(source_id="s", batch_id="b", drift_detected=True, drift_type=drift_type,
                                 affected_columns=["amount"], drift_vector={"details": "the column moved"})

    async def go():
        diagnosed = await DiagnosticReflectorAgent().execute(AgentContext(
            user_prompt="Diagnose data drift", task_description="Analyze drift event",
            metadata={"drift_result": drift.model_dump(), "iteration": 0}))
        assert diagnosed.succeeded and "diagnosis" in diagnosed.artifacts
        diagnosis = diagnosed.artifacts["diagnosis"]
        shimmed = await SynthesisActuatorAgent().execute(AgentContext(
            user_prompt="Generate recovery shim", task_description="Create a JIT transformation",
            metadata={"diagnosis": diagnosis.model_dump(), "drift_result": drift.model_dump(),
                      "drift_type": drift_type.value, "drift_vector": drift.drift_vector, "recovery_id": "r"}))
        assert shimmed.succeeded
        return shimmed.artifacts["shim"]

    shim = asyncio.run(go())
    assert not asked
    assert shim.generation_method in ("template", "fallback", "escalation"), shim.generation_method
