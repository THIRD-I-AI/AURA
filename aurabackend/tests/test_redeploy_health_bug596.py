"""BUG-596: redeploy.sh waited for `curl -fsS http://localhost/health`, which Caddy answers
with a 308 redirect to https; curl -f treats a redirect as success, so every deploy reported
"Redeployed" whether or not the gateway came up. It now waits for the gateway container's own
Docker healthcheck, which calls /health on :8000 inside the container."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from test_restore_drill import BASH, _posix, needs_bash

ROOT = Path(__file__).resolve().parents[2]


def _health_wait() -> str:
    script = (ROOT / "deploy/aws-free-tier/redeploy.sh").read_text(encoding="utf-8")
    return script.split("Waiting for the gateway", 1)[1]


def test_redeploy_no_longer_trusts_the_redirected_localhost_probe():
    assert "curl -fsS -o /dev/null http://localhost/health" not in _health_wait()


def test_redeploy_waits_for_the_containers_own_healthcheck():
    wait = _health_wait()
    assert "docker inspect --format '{{.State.Health.Status}}'" in wait
    assert '"$status" = "healthy"' in wait
    compose = (ROOT / "deploy/aws-free-tier/docker-compose.yml").read_text(encoding="utf-8")
    gateway = compose.split("  api_gateway:", 1)[1].split("\n  uasr_service:", 1)[0]
    assert "healthcheck:" in gateway and "localhost:8000/health" in gateway


@needs_bash
def test_the_repository_is_marked_safe_once_however_often_the_script_runs(tmp_path):
    """BUG-638: every run appended the same line, and cron runs it 96 times a day: 10,310 lines on the live server."""
    script = (ROOT / "deploy/aws-free-tier/redeploy.sh").read_text(encoding="utf-8")
    step = script[script.index("sudo git config --global"):script.index('echo "==> Fetching..."')]
    env = {**os.environ, "HOME": _posix(tmp_path), "GIT_CONFIG_NOSYSTEM": "1", "MSYS_NO_PATHCONV": "1"}
    run = subprocess.run(
        [BASH, "-c", f'set -euo pipefail; sudo() {{ "$@"; }}; REPO_ROOT=/opt/aura\n{step}\n{step}\n{step}'
                     "\ngit config --global --get-all safe.directory"],
        capture_output=True, text=True, env=env, cwd=tmp_path, timeout=60)
    assert run.returncode == 0, run.stderr
    assert run.stdout.splitlines() == ["/opt/aura"]
