"""What the READMEs say about repairs is what the service does (BUG-648).

The front README described a repair engine two versions old, and the package's first example promised a repair
UASR does not make. The numbers are read from the benchmark's floor and the example is run as it is printed."""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, str(_REPO / "uasr_sdk" / "src"))
sys.path.insert(0, str(_REPO / "uasr_sdk" / "examples"))

import uasr_client  # noqa: E402
import vendor_feed_demo as demo  # noqa: E402


def _text(path: str) -> str:
    return (_REPO / path).read_text(encoding="utf-8")


@pytest.mark.parametrize("name, lane, trials", [
    ("Synthetic data", "synthetic", "500"), ("Public datasets", "real", "50"), ("A stream over time", "steady", "500")])
def test_the_accuracy_table_is_the_benchmarks_floor(name, lane, trials):
    floor = json.loads(_text("aurabackend/tests/accuracy/accuracy_floor.json"))[lane][trials]
    missed = floor["silent_miss"] + floor["missed_alert"]
    assert f"| {name} | {floor['trials']:,} | {floor['recall']:.1%} | 0 | {missed} |" in _text("README.md")


def test_the_settings_the_readme_describes_have_those_defaults(monkeypatch):
    from agents import langgraph_orchestrator

    monkeypatch.delenv("AURA_DPC_CHAT_ENABLED", raising=False)
    monkeypatch.delenv("AURA_DPC_ENABLED", raising=False)
    assert langgraph_orchestrator._dpc_chat_enabled()
    readme = _text("README.md")
    assert "`AURA_DPC_CHAT_ENABLED=0` turns it off" in readme
    assert "UASR_RISK_TIERED" not in readme  # ADR-002 replaced it: no setting lets an unproven repair touch data


def test_the_packages_first_example_runs_as_printed(monkeypatch, capsys):
    example = re.search(r"## Python\s+```python\n(.*?)```", _text("uasr_sdk/README.md"), re.S)
    assert example
    service = demo.InProcessService()
    try:
        real = uasr_client.UASRClient
        monkeypatch.setattr(uasr_client, "UASRClient",
                            lambda url, api_key=None: real("http://uasr.local", transport=service))
        exec(example.group(1), {"TOKEN": "unused"})  # noqa: S102 -- our own README, run in this process
    finally:
        service.shutdown()
    assert capsys.readouterr().out.split("\n")[:3] == ["400 rows to load, 0 held", "rename amount", "retype amount"]
