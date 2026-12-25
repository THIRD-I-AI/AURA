"""BUG-668: the documented production install starts, runs the image and keeps its data.

docs/DEPLOYMENT.md option A1 is docker-compose.yml plus docker-compose.prod.yml plus a
filled-in aurabackend/.env.prod.example. Nothing ran it before: four services refused
their own settings, every service ran the mounted source folder, and the folders for
uploads and webhooks belonged to root. .github/workflows/production-install.yml boots
the real thing; these checks read the same files without Docker.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_deploy_compose_env_names import _NOT_OURS, _python_sources

yaml = pytest.importorskip("yaml")

_BACKEND = Path(__file__).resolve().parents[1]
_REPO = _BACKEND.parent


class _Loader(yaml.SafeLoader):
    """Compose's own tags (`!reset []`, `!override [...]`) become (tag, list)."""


_Loader.add_multi_constructor("!", lambda loader, tag, node: (tag, loader.construct_sequence(node)))


def _services(path: str) -> dict:
    return yaml.load((_REPO / path).read_text(encoding="utf-8"), Loader=_Loader)["services"]


_BASE, _PROD = _services("docker-compose.yml"), _services("docker-compose.prod.yml")


def _as_dict(env) -> dict:
    return dict(env or {}) if not isinstance(env, list) else dict(str(e).split("=", 1) for e in env)


def _env(service: str) -> dict:
    return {**_as_dict(_BASE.get(service, {}).get("environment")), **_as_dict(_PROD.get(service, {}).get("environment"))}


def _mounts(service: str) -> list:
    """What Compose makes of the two files: it ADDS a plain list to the base file's one."""
    base, prod = (f.get(service, {}).get("volumes") or [] for f in (_BASE, _PROD))
    return list(prod[1]) if isinstance(prod, tuple) else [*base, *prod]


_STATEFUL = [name for name in _PROD if _env(name).get("ENVIRONMENT") == "production"]


# The values the template's first lines tell the reader to fill in.
_TO_FILL_IN = {
    "DB_PASSWORD", "SECRET_KEY", "AURA_CREDENTIAL_ENCRYPTION_KEY", "AURA_SIGNING_PRIVATE_KEY_HEX", "AURA_PII_TOKEN_KEY",
}


def _filled_in_template() -> dict:
    text = (_BACKEND / ".env.prod.example").read_text(encoding="utf-8")
    env = {k: v.split(" #")[0].strip() for k, v in re.findall(r"^([A-Z_0-9]+)=(.*)$", text, re.M)}
    assert {name for name, value in env.items() if not value} - {"GEMINI_API_KEY", "GROQ_API_KEY"} == _TO_FILL_IN
    assert all(name in text.split("# ──")[0] for name in _TO_FILL_IN)
    return {**env, **dict.fromkeys(_TO_FILL_IN, "ab" * 32)}


@pytest.mark.parametrize("service", _STATEFUL)
def test_the_settings_load_from_the_filled_in_template(service):
    template = _filled_in_template()
    env = {
        name: re.sub(r"\$\{(\w+)(?::-([^}]*))?\}", lambda m: template.get(m[1]) or m[2] or "", str(value))
        for name, value in _env(service).items()
    }
    env = {**template, **env}
    env.pop("PYTHONPATH", None)
    keep = {k: v for k, v in os.environ.items() if k in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "USERPROFILE", "LD_LIBRARY_PATH")}
    run = subprocess.run(
        [sys.executable, "-c", "from shared.config import settings; assert settings.is_production"],
        cwd=_BACKEND, env={**keep, **env, "PYTHONUTF8": "1"}, capture_output=True, text=True, encoding="utf-8",
    )
    assert run.returncode == 0, run.stderr[-1500:]


def test_the_production_services_were_found():
    assert set(_STATEFUL) == {"api_gateway", "metadata_store", "scheduler_service", "uasr_service"}


def test_no_service_mounts_a_folder_of_the_host_over_its_image():
    from_host = {s: [m for m in _mounts(s) if m.startswith((".", "/", "~"))] for s in {**_BASE, **_PROD}}
    assert {s: m for s, m in from_host.items() if m} == {}


def test_no_production_service_reloads_on_file_changes():
    def command(service):
        return str(_PROD.get(service, {}).get("command") or _BASE.get(service, {}).get("command") or "")
    assert [s for s in {**_BASE, **_PROD} if "--reload" in command(s)] == []


def test_volumes_sit_on_folders_the_app_may_write():
    """A volume takes the owner of the image's folder it covers; one over a folder the image lacks is root's."""
    dockerfile = (_BACKEND / "Dockerfile").read_text(encoding="utf-8")
    owned = {folder for line in re.findall(r"chown -R aura:aura ([^\n&]+)", dockerfile) for folder in line.split()}
    assert "/data" in owned
    ours = [s for s in _PROD if "image" not in _PROD[s] and "image" not in _BASE.get(s, {})]
    wrong = [f"{s}: {m}" for s in ours for m in _mounts(s) if m.split(":")[1] not in owned]
    assert wrong == []


@pytest.mark.parametrize("service", _STATEFUL)
def test_every_folder_a_service_writes_is_on_the_data_volume(service):
    assert "aura-data:/data" in _mounts(service)
    folders = {k: v for k, v in _env(service).items() if k.endswith(("_DIR", "_ROOT", "_PATH")) and k != "PYTHONPATH"}
    assert "AURA_AUDIT_DIR" in folders
    assert {k: v for k, v in folders.items() if not str(v).startswith("/data/")} == {}


@pytest.mark.parametrize("service", ["api_gateway", "uasr_service"])
def test_what_the_live_site_keeps_is_kept_here_too(service):
    live = _as_dict(_services("deploy/aws-free-tier/docker-compose.yml")[service]["environment"])
    kept = {k for k, v in live.items() if k.endswith(("_DIR", "_ROOT", "_PATH")) and str(v).startswith("/data/")}
    assert "AURA_AUDIT_DIR" in kept
    # Here the UASR state is in Redis, not in that file.
    assert kept - {"UASR_STATE_PATH"} - set(_env(service)) == set()


def test_the_web_server_lets_through_every_upload_the_gateway_takes():
    from shared.service_factory import create_service

    api = (_REPO / "frontend" / "nginx.conf").read_text(encoding="utf-8").split("location /api/ {")[1].split("}")[0]
    limits = [m.kwargs["max_bytes"] for m in create_service(name="x", service_tag="x").user_middleware if "max_bytes" in m.kwargs]
    assert len(limits) == 2
    assert int(re.search(r"client_max_body_size (\d+)m;", api)[1]) * 1024 * 1024 >= max(limits)


def test_the_rate_limits_count_each_visitor_and_nobody_can_choose_an_address():
    """The gateway believes the last address in X-Forwarded-For, so only a proxy may reach it."""
    assert _env("api_gateway")["AURA_TRUST_FORWARDED_FOR"] == "true"
    assert _PROD["api_gateway"]["ports"] == ("override", ["127.0.0.1:8000:8000"])
    nginx = (_REPO / "frontend" / "nginx.conf").read_text(encoding="utf-8")
    assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;" in nginx


def test_every_name_the_production_file_sets_is_read_by_the_backend():
    names = {n for s in _PROD for n in _as_dict(_PROD[s].get("environment"))} - _NOT_OURS - {"POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"}
    text = "\n".join(_python_sources())
    assert sorted(n for n in names if not re.search(rf"['\"]{n}['\"]", text)) == []
