"""BUG-705: the server took each new build's images, but its compose file stayed at the commit of a feature branch,
the only one its clone fetched. The images now decide: redeploy.sh checks out the commit that they carry."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_restore_drill import BASH, _posix, needs_bash

SCRIPT = Path(__file__).resolve().parents[2] / "deploy/aws-free-tier/redeploy.sh"
DOCKER = """#!/usr/bin/env bash
case "$*" in
    "compose config --images api_gateway") echo ghcr.io/aura/aura:latest-causal ;;
    "image inspect"*aura:latest-causal) printf 'PATH=/bin\\n%s\\n' "$IMAGE_ENV" ;;
    "compose up -d") cp docker-compose.yml "$STARTED_WITH" ;;
    "compose ps"*) echo gateway ;;
    "inspect"*) echo healthy ;;
esac
"""


def _git(where: Path, *args: str) -> str:
    who = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.autocrlf=false")
    return subprocess.run(["git", *who, *args], cwd=where, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture()
def box(tmp_path):
    """A server whose clone only follows `feature`, with main two builds and one text change ahead of it."""
    origin, server, bin_dir = tmp_path / "origin", tmp_path / "server", tmp_path / "bin"
    deploy = origin / "deploy/aws-free-tier"
    deploy.mkdir(parents=True)
    _git(tmp_path, "init", "-q", "-b", "main", "origin")
    shutil.copy(SCRIPT, deploy / "redeploy.sh")
    (deploy / "env-backup.sh").write_bytes(b"#!/usr/bin/env bash\n")
    commits = {}
    for build in ("first", "second", "third", "text"):
        (origin / "notes.md" if build == "text" else deploy / "docker-compose.yml").write_text(build, encoding="utf-8")
        _git(origin, "add", "-A")
        _git(origin, "commit", "-q", "-m", build)
        commits[build] = _git(origin, "rev-parse", "HEAD")
        if build == "first":
            _git(origin, "branch", "feature")
    _git(tmp_path, "clone", "-q", "--single-branch", "--branch", "feature", _posix(origin), "server")
    bin_dir.mkdir()
    for name, text in (("docker", DOCKER), ("sudo", '#!/usr/bin/env bash\nexec "$@"\n')):
        (bin_dir / name).write_bytes(text.encode())
        (bin_dir / name).chmod(0o755)

    def redeploy(image_env: str):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AURA_", "GIT_"))}
        env.update(PATH=str(bin_dir) + os.pathsep + env["PATH"], HOME=_posix(tmp_path), GIT_CONFIG_NOSYSTEM="1",
                   IMAGE_ENV=image_env, STARTED_WITH=_posix(tmp_path / "started-with"))
        run = subprocess.run([BASH, _posix(server / "deploy/aws-free-tier/redeploy.sh")], capture_output=True,
                             text=True, env=env, cwd=tmp_path, timeout=90)
        started = tmp_path / "started-with"
        return run, started.read_text(encoding="utf-8") if started.exists() else None, _git(server, "rev-parse", "HEAD")

    return redeploy, commits


@needs_bash
@pytest.mark.parametrize("build", ["third", "second"], ids=["the newest images", "an older build, to roll back"])
def test_the_containers_start_with_the_compose_file_of_their_own_build(box, build):
    redeploy, commits = box
    run, started_with, head = redeploy(f"AURA_GIT_SHA={commits[build]}")
    assert run.returncode == 0, run.stderr
    assert (started_with, head) == (build, commits[build])
    assert f"Images and deploy files are at {commits[build]}" in run.stdout


@needs_bash
def test_images_that_do_not_name_their_commit_change_nothing(box):
    redeploy, commits = box
    run, started_with, head = redeploy("OTHER=1")
    assert run.returncode != 0 and "does not say which commit it was built from" in run.stderr
    assert (started_with, head) == (None, commits["first"])
