"""The deployed containers fit the server, and the gateway's limit fits the work it does.

BUG-649: the server moved to a machine with twice the memory and the gateway kept the limit of the old one.
At rest it filled 480 of its 520 MiB, so the process that tests a cause in a user's own file had 40 MiB to
start in: it swapped while it loaded its libraries, and the certificate came out with one method instead of two.
Nothing failed and nothing was logged as an error."""
from __future__ import annotations

from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml", reason="pyyaml needed to parse the compose file")

_COMPOSE = Path(__file__).resolve().parents[2] / "deploy" / "aws-free-tier" / "docker-compose.yml"

# Measured on the live t4g.small, 2026-12-23. Measure again before changing one.
SERVER_MIB = 1840
SYSTEM_MIB = 300   # Linux, Docker and the SSM agent
GATEWAY_MIB = 480  # at rest, after a round of the live checks
AUDIT_MIB = 440    # peak of one test of a cause in a process of its own
CODE_DEFAULT_WORKERS = 2  # audit_worker.get_audit_pool


@pytest.fixture(scope="module")
def running() -> dict:
    services = yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))["services"]
    return {name: s for name, s in services.items() if not s.get("profiles")}


def _mib(limit: str) -> int:
    assert limit.endswith("m"), limit
    return int(limit[:-1])


def test_the_gateway_has_room_for_the_tests_it_runs_at_once(running):
    gateway = running["api_gateway"]
    workers = int(gateway["environment"].get("AUDIT_POOL_WORKERS", CODE_DEFAULT_WORKERS))
    assert GATEWAY_MIB + workers * AUDIT_MIB <= _mib(gateway["mem_limit"])


def test_all_limits_together_fit_the_server(running):
    assert SYSTEM_MIB + sum(_mib(s["mem_limit"]) for s in running.values()) <= SERVER_MIB
