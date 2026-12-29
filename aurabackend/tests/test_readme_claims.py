"""What the READMEs say about repairs is what the service does (BUG-648), and the names in the root documents
exist (BUG-674).

The front README described a repair engine two versions old, and the package's first example promised a repair
UASR does not make. The numbers are read from the benchmark's floor and the example is run as it is printed."""
from __future__ import annotations

import json
import logging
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


_ROOT_DOCS = ["README.md", "ARCHITECTURE.md", "ENTERPRISE.md"]
_LOOK_IN = [_REPO / folder for folder in ("", "aurabackend", "frontend/src", "docs")]


@pytest.fixture(scope="module")
def source_code() -> str:
    skip = {"node_modules", "tests", ".venv", "dist"}
    kinds = {".py", ".ts", ".tsx", ".yml", ".yaml", ".sh", ".example"}
    return "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for top in ("aurabackend", "frontend/src", "deploy", "uasr_sdk") for path in (_REPO / top).rglob("*")
        if path.suffix in kinds and path.is_file() and not skip & set(path.relative_to(_REPO).parts))


@pytest.fixture(scope="module")
def routes() -> set:
    from api_gateway.main import app

    return {(method, re.sub(r"\{[^}]+\}", "{}", route.path))
            for route in app.routes for method in getattr(route, "methods", None) or ()}


@pytest.mark.parametrize("doc", _ROOT_DOCS)
def test_files_settings_and_routes_a_root_document_names_exist(doc, source_code, routes):
    text = _text(doc)
    files = set(re.findall(r"`([\w./-]+(?:\.(?:py|md|yml|yaml|ts|tsx|sh|ps1|html|json)|/))`", text))
    missing = [f for f in files if not f.startswith((".", "/"))
               and not any((base / f).exists() for base in _LOOK_IN)
               and not ("/" not in f and any(_REPO.glob(f"*/**/{f}")))
               and f'"{f}"' not in source_code]  # a file that AURA writes while it runs

    settings = set(re.findall(r"\b(?:AURA|UASR)_[A-Z0-9_]*[A-Z0-9]\b(?!\.md)", text))
    missing += [s for s in settings if not re.search(rf"\b{s}\b", source_code)]

    for method, path in set(re.findall(r"\b(GET|POST|PUT|PATCH|DELETE) (/[\w/{}.-]*)", text)):
        path = re.sub(r"\{[^}]+\}", "{}", path.rstrip("."))
        if not {(method, path), (method, "/api/v1" + path)} & routes:
            missing.append(f"{method} {path}")
    assert missing == []


@pytest.mark.parametrize("doc", _ROOT_DOCS)
def test_links_in_a_root_document_lead_somewhere(doc):
    broken = []
    for target in re.findall(r"\]\((?!https?:)([^)\s]+)\)", _text(doc)):
        path, _, anchor = target.partition("#")
        page = _REPO / (path or doc)
        if not page.exists():
            broken.append(target)
        elif anchor:
            headings = re.findall(r"^#+ (.+)$", page.read_text(encoding="utf-8"), re.M)
            if anchor not in {re.sub(r"[^\w\- ]", "", h.lower()).strip().replace(" ", "-") for h in headings}:
                broken.append(target)
    assert broken == []


def test_the_limits_in_the_review_guide_are_the_defaults(monkeypatch):
    from agents.dpc_verifier import dpc_timeout
    from api_gateway.routers.auth import _session_max_seconds
    from shared.config import AuraSettings

    for name in ("AURA_SESSION_MAX_HOURS", "AURA_DPC_TIMEOUT_S"):
        monkeypatch.delenv(name, raising=False)
    default = {name: field.default for name, field in AuraSettings.model_fields.items()}
    guide = " ".join(_text("ENTERPRISE.md").split())
    assert f"A token lasts {default['access_token_expire_minutes']} minutes" in guide
    assert f"for up to {_session_max_seconds() / 3600:.0f} hours" in guide
    assert default["rate_limit_window_seconds"] == default["auth_rate_limit_window_seconds"] == 60
    assert (f"{default['rate_limit_requests']} requests a minute for each address, and "
            f"{default['auth_rate_limit_requests']} for signing in") in guide
    assert f"stopped after {dpc_timeout():.0f} seconds" in guide


def test_the_packages_first_example_runs_as_printed(monkeypatch, capsys, caplog):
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
    logging.getLogger("aura.test").error("the demo gave the log back")
    assert "the demo gave the log back" in caplog.text
