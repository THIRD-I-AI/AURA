"""Throwaway: names the test after which the state of logging, or of the AI provider's module, is another one."""
import logging
import os
import sys

import pytest

_OUT = f"/tmp/logwatch_{os.environ.get('PYTEST_XDIST_WORKER', 'main')}.txt"
_last = None


def _state():
    main = sys.modules.get("api_gateway.main")
    provider = sys.modules.get("shared.llm_provider")
    own = getattr(main, "logger", None)
    named = logging.root.manager.loggerDict.get("api_gateway.main")
    return {
        "disable": logging.root.manager.disable,
        "root_level": logging.root.level,
        "root_disabled": logging.root.disabled,
        "main_logger": None if own is None else (type(own).__name__, own.disabled, own.level, own.propagate, own is named),
        "parent": None if own is None else getattr(own.parent, "name", own.parent),
        "disabled_loggers": sorted(n for n, x in logging.root.manager.loggerDict.items() if getattr(x, "disabled", False))[:5],
        "get_llm": None if provider is None else (type(provider.get_llm).__name__, getattr(provider.get_llm, "__module__", None)),
        "provider_env": os.environ.get("AURA_LLM_PROVIDER"),
        "logger_class": logging.getLoggerClass().__name__,
        "raise": logging.raiseExceptions,
    }


def _write(text):
    with open(_OUT, "a", encoding="utf-8") as out:
        out.write(text + "\n")


def pytest_runtest_logfinish(nodeid, location):
    global _last
    state = _state()
    if state != _last:
        _write(f"AFTER {nodeid} {state}")
        _last = state


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    watched = "unknown_ai_provider" in item.nodeid
    if watched:
        _write(f"BEFORE THE CALL {_state()} handlers={logging.root.handlers}")
    outcome = yield
    if watched:
        _write(f"AFTER THE CALL {_state()} handlers={logging.root.handlers} outcome={outcome.excinfo}")
