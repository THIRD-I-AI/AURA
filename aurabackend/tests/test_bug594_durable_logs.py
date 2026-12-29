"""BUG-594: production kept no durable request or application logs. Every deploy recreates the
containers (every 15 minutes while main changes) and Docker's own log goes with them, so a past
incident -- BUG-189's exposure window, for one -- could not be investigated.

The fix is configuration, so these tests pin the configuration: each service writes its own
rotated file on a volume that survives container replacement, Caddy keeps a rotated access log on
its own volume, and neither log can carry a credential. One test hands the Caddyfile to the real
Caddy when Docker is available, because a syntax error there takes the whole site down on the next
deploy."""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

yaml = pytest.importorskip("yaml", reason="pyyaml needed to parse the compose file")

_BACKEND = Path(__file__).resolve().parents[1]
_DEPLOY = _BACKEND.parent / "deploy" / "aws-free-tier"
_COMPOSE = _DEPLOY / "docker-compose.yml"
_CADDYFILE = _DEPLOY / "Caddyfile"


def _services() -> dict:
    if not _COMPOSE.exists():
        pytest.skip(f"deploy compose not present at {_COMPOSE}")
    return yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))["services"]


def _env(service: dict) -> dict:
    env = service.get("environment") or {}
    if isinstance(env, dict):
        return {str(k): str(v) for k, v in env.items()}
    return dict(str(item).split("=", 1) for item in env)


@pytest.mark.parametrize("service, filename", [("api_gateway", "gateway.log"), ("uasr_service", "uasr.log")])
def test_each_service_logs_to_its_own_file_on_the_data_volume(service, filename):
    services = _services()[service]
    assert _env(services).get("LOG_FILE") == f"/data/logs/{filename}"
    assert "aura-data:/data" in services["volumes"], "the log would land inside the container"
    assert services["logging"]["options"]["max-size"] == "10m", "Docker's own copy would grow until the disk is full"


def test_no_two_services_share_a_log_file():
    paths = [_env(s).get("LOG_FILE") for s in _services().values() if _env(s).get("LOG_FILE")]
    assert len(paths) == len(set(paths)) >= 2


def test_caddy_keeps_its_access_log_on_a_volume_that_survives_redeploys():
    caddy = _services()["caddy"]
    assert "caddy-data:/data" in caddy["volumes"]
    text = _CADDYFILE.read_text(encoding="utf-8")
    assert "output file /data/logs/access.log" in text
    for setting in ("roll_size", "roll_keep ", "roll_keep_for"):
        assert setting in text, f"the access log is not rotated: {setting} missing"


def test_the_access_log_redacts_every_place_this_api_carries_a_credential():
    text = _CADDYFILE.read_text(encoding="utf-8")
    # query parameters the collaboration WebSocket accepts (api_gateway/routers/collab.py)
    assert re.search(r"request>uri query \{[^}]*replace token REDACTED", text, re.S)
    assert re.search(r"request>uri query \{[^}]*replace api_key REDACTED", text, re.S)
    # the one custom auth header (Caddy canonicalises X-API-Key to X-Api-Key)
    assert "request>headers>X-Api-Key replace REDACTED" in text
    # nothing may switch Caddy's own redaction of Authorization/Cookie off
    assert "log_credentials" not in text


def test_the_gateway_reads_the_log_path_from_the_variable_compose_sets():
    from shared.config import AuraSettings

    assert AuraSettings.model_fields["log_file"].alias == "LOG_FILE"


@pytest.fixture
def fresh_logging(monkeypatch):
    """setup_logging is idempotent per process; give the test its own root logger state."""
    import shared.logging_config as lc

    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    monkeypatch.setattr(lc, "_CONFIGURED", False)
    yield lc
    for handler in list(root.handlers):
        if handler not in saved_handlers:
            root.removeHandler(handler)
            handler.close()
    root.setLevel(saved_level)


def test_the_application_creates_the_log_directory_and_writes_a_rotating_file(fresh_logging, tmp_path):
    """/data/logs does not exist on a box that has never logged to it."""
    from logging.handlers import RotatingFileHandler

    target = tmp_path / "logs" / "gateway.log"
    fresh_logging.setup_logging(log_file=str(target))
    logging.getLogger("aura.test").info("a line that must survive the container")
    for handler in logging.getLogger().handlers:
        handler.flush()
    assert target.exists() and "a line that must survive the container" in target.read_text(encoding="utf-8")
    rotating = [h for h in logging.getLogger().handlers if isinstance(h, RotatingFileHandler)]
    assert rotating and rotating[0].maxBytes == 10 * 1024 * 1024 and rotating[0].backupCount == 5


def test_an_unwritable_log_path_does_not_stop_the_service_from_starting(fresh_logging, tmp_path, capsys):
    """A log file that cannot be opened must cost the file, not the process: the gateway would
    otherwise crash-loop on a volume it cannot write, and the site would be down."""
    blocker = tmp_path / "not_a_directory"
    blocker.write_text("a file where a directory is needed", encoding="utf-8")
    fresh_logging.setup_logging(log_file=str(blocker / "logs" / "gateway.log"))  # must not raise
    logging.getLogger("aura.test").warning("still logging to stdout")
    assert "still logging to stdout" in capsys.readouterr().out


def test_request_logging_never_includes_the_query_string():
    """The file keeps what the request middleware logs, so a credential in a query parameter
    must not be in it: the middleware logs request.url.path only."""
    source = (_BACKEND / "shared" / "middleware.py").read_text(encoding="utf-8")
    assert "request.url.path" in source
    assert not re.search(r"logger\.[a-z]+\([^)]*request\.url(?!\.path)\b", source), "a log call prints the full URL"
    assert "query_string" not in source


def _docker_ready() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@pytest.mark.skipif(not _docker_ready(), reason="needs a reachable Docker daemon to run the real Caddy")
def test_the_caddyfile_is_valid_for_the_real_caddy():
    """A syntax error here makes Caddy exit and takes the whole site down on the next deploy."""
    run = subprocess.run(
        ["docker", "run", "--rm", "-e", "AURA_DOMAIN=aura.example.test",
         "-v", f"{_CADDYFILE.resolve()}:/etc/caddy/Caddyfile:ro", "caddy:2-alpine",
         "caddy", "validate", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"],
        capture_output=True, text=True, timeout=300,
    )
    output = run.stdout + run.stderr
    if run.returncode != 0 and re.search(r"toomanyrequests|pull access denied|failed to resolve|TLS handshake|no such host", output, re.I):
        pytest.skip(f"could not pull the caddy image: {output[-200:]}")
    assert run.returncode == 0, output[-800:]
    assert "Valid configuration" in output


_START = """
import asyncio, logging
from shared.logging_config import get_logger
log = get_logger("aura.test")
root = logging.getLogger()
before = root.level, list(root.handlers)
log.info("a line from before the migrations")
from shared.db_migrations import run_migrations_to_head
asyncio.run(run_migrations_to_head())
log.info("a line from after the migrations")
assert (root.level, list(root.handlers)) == before
"""


def test_the_log_goes_on_after_the_migrations(tmp_path):
    """BUG-741: the gateway migrates its database inside its own process at every start, and alembic's logging settings
    replaced the log file there. In a process of its own, because alembic/env.py keeps state in its modules."""
    log = tmp_path / "gateway.log"
    url = f"sqlite+aiosqlite:///{(tmp_path / 'aura.db').as_posix()}"
    env = {**os.environ, "LOG_FILE": str(log), "LOG_LEVEL": "INFO",
           "METADATA_DATABASE_URL": url, "GATEWAY_DATABASE_URL": url, "AURA_LEDGER_DATABASE_URL": url}
    start = subprocess.run([sys.executable, "-c", _START], cwd=_BACKEND, env=env, capture_output=True, text=True, timeout=300)

    text = log.read_text(encoding="utf-8")
    assert "a line from before the migrations" in text
    assert "a line from after the migrations" in text
    assert start.returncode == 0, start.stderr


@pytest.mark.parametrize("json_output", [False, True])
def test_the_log_holds_no_password_and_no_email_address(fresh_logging, tmp_path, json_output):
    target = tmp_path / "gateway.log"
    fresh_logging.setup_logging(log_file=str(target), json_output=json_output)
    log = logging.getLogger("aura.test")
    log.info("ready (url=%s)", "postgresql+asyncpg://aura:S3cret@db:5432/aura")
    log.warning("User with email '%s' already exists", "ann.lee+x@example.com", extra={"owner": "ann.lee@example.com"})
    try:
        raise ValueError("no answer from redis://:S3cret@cache:6379/0")
    except ValueError:
        log.exception("no cache")

    text = target.read_text(encoding="utf-8")
    assert "S3cret" not in text and "ann.lee" not in text
    assert "postgresql+asyncpg://***@db:5432/aura" in text and "'***@example.com'" in text
    assert "redis://***@cache:6379/0" in text
