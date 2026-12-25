#!/usr/bin/env bash
#
# AURA — bring the box to one build: its images, and this repo's deploy files (docker-compose.yml, Caddyfile)
# at the commit those images were built from.
#
# WHY THE IMAGES DECIDE: these used to be two steps that each found "the newest" for themselves, and twice the
# box ran new images with an old compose file: once because one step was forgotten (BUG-015), once because its
# clone fetched a feature branch, so `origin/main` never moved (BUG-705).
#
# USAGE (from anywhere; cd's into the repo root itself):
#   ./redeploy.sh              # the build that AURA_TAG in .env names: `latest`, or one commit's (README.md)
#
# Exits non-zero and leaves the box UNCHANGED (git checkout only moves after
# a successful image pull and a clean fetch; containers only recreate last) if
# any step fails — never leaves a half-applied redeploy the way the Aug 31
# incident did.
set -euo pipefail

[ $# -eq 0 ] || { echo "redeploy.sh takes no arguments: AURA_TAG in .env names the build" >&2; exit 2; }

REPO_ROOT="${AURA_REPO_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
COMPOSE_DIR="$REPO_ROOT/deploy/aws-free-tier"

# BUG-341: `git checkout` below rewrites THIS file while bash is still reading it
# (bash reads a script incrementally, by byte offset), so a deploy that changed
# redeploy.sh ran a splice of the old and new versions. Run from a private copy.
if [ -z "${AURA_REDEPLOY_COPY:-}" ]; then
    copy="$(mktemp /tmp/aura-redeploy.XXXXXX.sh)"
    cp "${BASH_SOURCE[0]}" "$copy"
    AURA_REDEPLOY_COPY="$copy" AURA_REPO_ROOT="$REPO_ROOT" exec bash "$copy"
fi
trap 'rm -f "$AURA_REDEPLOY_COPY"' EXIT

# BUG-341: no step here had a time limit. The cron entry runs this under
# `flock -n`, so one run that hung (a stalled fetch or image pull) kept the lock
# and every later run skipped silently -- the box froze on one build while CI kept
# publishing images. Every network step now gives up instead.
FETCH_TIMEOUT=120
PULL_TIMEOUT=1200
UP_TIMEOUT=300

# Running via `sudo` (interactively or from cron) hits git's dubious-ownership
# check whenever $REPO_ROOT isn't owned by root. Done here rather than as a
# one-time manual step, which an unattended cron job can't do for itself, and
# only when missing: `--add` appends a line on every run (BUG-638).
sudo git config --global --get-all safe.directory | grep -qxF "$REPO_ROOT" \
    || sudo git config --global --add safe.directory "$REPO_ROOT"

cd "$COMPOSE_DIR"

# BUG-341: nothing ever removed superseded images, so each deploy left another
# full set (the causal image alone is GBs) until a pull failed for lack of disk
# and the box stayed on the old build. Images no container uses, older than a
# day, are removed before pulling; the running ones are kept.
echo "==> Disk before pull: $(df -h / | awk 'NR==2 {print $4 " free of " $2}')"
sudo docker image prune -af --filter "until=24h" >/dev/null || true

echo "==> Pulling images..."
sudo timeout "$PULL_TIMEOUT" docker compose pull

image="$(sudo docker compose config --images api_gateway)"
COMMIT="$(sudo docker image inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$image" | sed -n 's/^AURA_GIT_SHA=//p')"

# By its id: whatever branch this clone was set up to follow, the commit is found.
echo "==> Checking out ${COMMIT:?$image does not say which commit it was built from}..."
sudo timeout "$FETCH_TIMEOUT" git fetch origin "$COMMIT"
sudo git checkout "$COMMIT"

# BUG-581: the disaster-recovery copy of .env must follow every change to it. A
# failure is reported but never blocks the deploy.
./env-backup.sh || echo "!! .env's SSM copy was not refreshed (see above); deploy continues" >&2

echo "==> Recreating containers..."
sudo timeout "$UP_TIMEOUT" docker compose up -d

# BUG-596: this used to curl http://localhost/health, which Caddy answers with a 308
# redirect to https, and `curl -f` counts a redirect as success -- so every deploy said
# "Redeployed" whether or not the gateway came up. The container's own healthcheck
# (docker-compose.yml) calls the gateway's /health on :8000 inside the container.
echo "==> Waiting for the gateway container to report healthy..."
for _ in $(seq 1 150); do
    gateway="$(sudo docker compose ps -q api_gateway 2>/dev/null || true)"
    status="$(sudo docker inspect --format '{{.State.Health.Status}}' "$gateway" 2>/dev/null || true)"
    if [ "$status" = "healthy" ]; then
        echo "==> Redeployed. Images and deploy files are at $COMMIT"
        exit 0
    fi
    sleep 2
done

echo "!! Gateway container did not report healthy within 300s after redeploy (last status: ${status:-none})." >&2
echo "!! Images and deploy files are at $COMMIT — check 'docker compose logs' before assuming this deploy is good." >&2
exit 1
