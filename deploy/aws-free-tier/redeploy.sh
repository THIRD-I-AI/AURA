#!/usr/bin/env bash
#
# AURA — atomically bring the box to the latest main + latest images.
#
# WHY THIS EXISTS: a redeploy here is really two independent steps — (1) git
# pull/checkout this repo (docker-compose.yml, Caddyfile, env-var wiring for
# new features) and (2) `docker compose pull && up -d` (new application
# images). Confirmed live 2026-09-02 (docs/BUG_REGISTRY.md BUG-015): on
# 2026-08-31 someone did step 2's `.env` half (AURA_TAG pinned -> latest) but
# never ran step 1, so the box's docker-compose.yml stayed frozen 15 days
# behind main even after the tag fix — new services, new env vars (e.g.
# BUG-013's UASR_APPROVAL_TIMEOUT_SECONDS) silently couldn't exist because the
# checked-out compose file had never heard of them. There is no CI/CD
# auto-deploy (`.github/workflows/cd.yml` only builds+pushes images to GHCR,
# never touches this box) and no working cron/systemd-timer redeploy either —
# this script exists so a human redeploy is one atomic action instead of a
# two-step sequence that's easy to do half of.
#
# USAGE (from anywhere; cd's into the repo root itself):
#   ./redeploy.sh              # deploy origin/main
#   ./redeploy.sh v0.1.5       # deploy a specific tag/branch/commit instead
#
# Exits non-zero and leaves the box UNCHANGED (git checkout only moves after
# a clean fetch; containers only recreate after a successful image pull) if
# any step fails — never leaves a half-applied redeploy the way the Aug 31
# incident did.
set -euo pipefail

REF="${1:-origin/main}"
REPO_ROOT="${AURA_REPO_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
COMPOSE_DIR="$REPO_ROOT/deploy/aws-free-tier"

# BUG-341: `git checkout` below rewrites THIS file while bash is still reading it
# (bash reads a script incrementally, by byte offset), so a deploy that changed
# redeploy.sh ran a splice of the old and new versions. Run from a private copy.
if [ -z "${AURA_REDEPLOY_COPY:-}" ]; then
    copy="$(mktemp /tmp/aura-redeploy.XXXXXX.sh)"
    cp "${BASH_SOURCE[0]}" "$copy"
    AURA_REDEPLOY_COPY="$copy" AURA_REPO_ROOT="$REPO_ROOT" exec bash "$copy" "$@"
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

echo "==> Fetching..."
cd "$REPO_ROOT"
sudo timeout "$FETCH_TIMEOUT" git fetch origin

echo "==> Checking out $REF..."
sudo git checkout "$REF"
DEPLOYED_SHA="$(sudo git rev-parse HEAD)"

cd "$COMPOSE_DIR"

# BUG-581: the disaster-recovery copy of .env must follow every change to it. A
# failure is reported but never blocks the deploy.
./env-backup.sh || echo "!! .env's SSM copy was not refreshed (see above); deploy continues" >&2

# BUG-341: nothing ever removed superseded images, so each deploy left another
# full set (the causal image alone is GBs) until a pull failed for lack of disk
# and the box stayed on the old build. Images no container uses, older than a
# day, are removed before pulling; the running ones are kept.
echo "==> Disk before pull: $(df -h / | awk 'NR==2 {print $4 " free of " $2}')"
sudo docker image prune -af --filter "until=24h" >/dev/null || true

echo "==> Pulling images..."
sudo timeout "$PULL_TIMEOUT" docker compose pull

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
        echo "==> Redeployed. HEAD is now $DEPLOYED_SHA"
        exit 0
    fi
    sleep 2
done

echo "!! Gateway container did not report healthy within 300s after redeploy (last status: ${status:-none})." >&2
echo "!! HEAD is $DEPLOYED_SHA — check 'docker compose logs' before assuming this deploy is good." >&2
exit 1
