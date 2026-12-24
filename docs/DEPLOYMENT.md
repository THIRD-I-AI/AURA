# AURA Deployment Guide

How to deploy AURA for the three targets the product must serve:

| Target | Where it runs | LLM inference | Egress |
|--------|---------------|---------------|--------|
| **A. Cloud** | Public/managed SaaS — k8s (Helm) or a single VM (Compose) | Cloud API (Groq / Gemini / OpenAI) | Open |
| **B. Semi-cloud / hybrid** | App in cloud or a customer DMZ | Customer-hosted OpenAI-compatible endpoint | Allowlisted to the endpoint + DB |
| **C. On-prem / air-gapped** | Entirely inside the customer network | Fully local (Ollama) | None |

Two mechanisms cover all three:

- **Docker Compose** — `docker-compose.yml` (dev base) + `docker-compose.prod.yml`
  (prod overrides). Best for a single host: one pilot VM, an on-prem box, a laptop.
- **Helm** — `deploy/helm/aura/`. Best for Kubernetes at multi-customer scale,
  with HPA / PDB / NetworkPolicy / TLS ingress / Prometheus.

The target is mostly a **configuration choice**, not a different build: the same
images, the same durable-state model, the same armed auth gates. Only the LLM
wiring and the egress posture change between A, B, and C — see
[The LLM mode matrix](#the-llm-mode-matrix).

**What is tested.** CI boots option A1 from this repository, runs the checks of
[Verify any deployment](#verify-any-deployment), replaces every container and checks
that nothing was lost (`.github/workflows/production-install.yml`). Nothing runs the
Helm chart or the offline setup (target C), and the chart does not start with its
default values (BUG-673). Take both as a starting point.

---

## The shared foundation (applies to every target)

### 1. Secrets and environment

Copy `aurabackend/.env.prod.example` to a repo-root `.env` and fill in the five blank
secrets. The file has the command that makes each one.

| Var | Purpose | Left blank |
|-----|---------|------------|
| `DB_PASSWORD` | Postgres password (db service + every backend DSN) | Compose stops with an error |
| `SECRET_KEY` | Signs the login tokens | The services refuse to start |
| `AURA_CREDENTIAL_ENCRYPTION_KEY` | Encrypts the database passwords users save. Changing it makes them unreadable | Saving a connection fails |
| `AURA_SIGNING_PRIVATE_KEY_HEX` | **Stable** ed25519 audit-cert signing key — generate once, never rotate (a new key invalidates every issued certificate) | A key is made once and kept on the data volume |
| `AURA_PII_TOKEN_KEY` | Turns personal values in reports into stable tokens | They read `[REDACTED]` instead |
| LLM vars | See [the matrix](#the-llm-mode-matrix) | No chat or SQL from plain questions |

Never commit real values. `.env.prod.example` carries names + guidance only.

### 2. Armed auth gates (the multi-tenant boundary)

With `ENVIRONMENT=production` the services refuse to start unless all three are set.
The first two make every data request authenticated and tenant-scoped (S42/S43):

- `AURA_JWT_ENABLED=true` — the master switch that installs `JWTAuthMiddleware`
  (`shared/service_factory.py`). Outside production it defaults to `false`: the app
  enforces no auth, and tenant isolation collapses to a single shared `default` bucket.
- `AURA_AUTH_MODE=password` — validates credentials when minting/checking JWTs.
  `open` mode is rejected at boot in production.
- `AURA_AUDIT_ENABLED=true` — the hash-chained record of every request, one file per
  day in `AURA_AUDIT_DIR`. The service must be able to write there: a record it cannot
  write is counted and logged, and the request goes through.

`CORS_ALLOWED_ORIGINS` must not contain `*` or an `http://` address; empty means the
same address only, which is right when the frontend container serves the app.

The prod Compose sets all of them in its `x-backend-env` anchor. If you write your own
overlay, do not drop them.

### 3. Durable state

| State of record | Backing | Notes |
|-----------------|---------|-------|
| Users, datasets metadata, gateway state, scheduler, UASR's records, the audit ledger | **Postgres** (volume `aura-pgdata`) | `DATABASE_URL` / `METADATA_DATABASE_URL` / `SCHEDULER_DATABASE_URL` / `GATEWAY_DATABASE_URL` / `AURA_LEDGER_DATABASE_URL` (`postgresql+asyncpg://…`) |
| Uploaded files | **Durable volume** `aura-data` at `AURA_UPLOADS_ROOT` (`/data/uploads`) | Per-tenant subdirs `data/uploads/<tenant>/` (S42). Or use object storage (S45) for true multi-node scale — see [Object storage](#object-storage-multi-node-scale). |
| Audit certificates, signing and receipt keys, the request record, webhooks, what pipelines write (files, DuckDB tables, streams) and the rows UASR held back | The same volume, under `/data` | With the stable signing key, certificates keep verifying after a restart. |
| UASR's baselines | **Redis**, append-only file on the volume `aura-redis` | Without them a pipeline's next run becomes its new baseline, faults included. |
| Query engine (DuckDB) | **In-memory by design** | Materializes the durable CSVs on the fly; not a store of record, needs no durability. |

### The LLM mode matrix

AURA's LLM layer is provider-agnostic and portable (S44). Set these in `.env`
(Compose — they flow to every backend via `env_file: .env`) or in
`values.env` / the secret (Helm). Pin one backend explicitly in production:

| Mode | Vars | Used by target |
|------|------|----------------|
| **Cloud API** | `AURA_LLM_PROVIDER=groq` (or `gemini`/`openai`) + the matching `GROQ_API_KEY` / `GEMINI_API_KEY` / `OPENAI_API_KEY` | A |
| **Customer-hosted endpoint** | `AURA_LLM_PROVIDER=openai` + `OPENAI_BASE_URL=http://your-host:8001/v1` (alias `AURA_LLM_BASE_URL`); key optional for self-hosted servers | B |
| **Fully local / air-gapped** | `AURA_LLM_PROVIDER=ollama` + `OLLAMA_BASE_URL=http://ollama:11434` + `OLLAMA_MODEL=llama3.1` | C |

Leave `AURA_LLM_PROVIDER` unset to auto-detect in `AURA_LLM_PROVIDERS` order
(default `groq,gemini,ollama,openai`, first available wins) — fine for dev,
not recommended for a pinned production deploy.

---

## Target A — Cloud (public / managed SaaS)

Cloud LLM API, public URL, durable managed state.

### Option A1 — Compose on a single VM (fastest pilot)

```bash
# on the VM, with Docker + the compose plugin installed
git clone <repo> && cd Data-Analyst-Agent
cp aurabackend/.env.prod.example .env        # then fill it in (see foundation §1)

# LLM: pin a cloud provider in .env
#   AURA_LLM_PROVIDER=groq
#   GROQ_API_KEY=...

docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
```

This builds the images and brings up Postgres, Redis, all backends on the armed
gates, and the nginx frontend on port **80**, which also passes `/api` on to the
gateway. The gateway's own port **8000** answers on the machine itself only. On an
empty 4-core machine this took six minutes. The 15 containers then used about 2 GB of
memory, and the gateway may grow to its limit of 2 GB while audits run.

**TLS / a real URL:** put a reverse proxy on the same machine. It needs port 80, so
set `AURA_WEB_PORT=127.0.0.1:8080` in `.env` first. With Caddy (auto-Let's-Encrypt):

```caddyfile
aura.your-company.com {
    handle /api/* {
        reverse_proxy 127.0.0.1:8000
    }
    handle {
        reverse_proxy 127.0.0.1:8080
    }
}
```

`/api` goes straight to the gateway, as on the live site: through both proxies the
gateway would see one address for everybody, and all users would share one rate limit.

**Backups:** nothing here makes them. Three volumes and `.env` are the whole state:

```bash
export COMPOSE_FILE=docker-compose.yml:docker-compose.prod.yml
docker compose exec -T db pg_dump -U aura -Fc aura > aura.dump
docker compose exec -T api_gateway tar -C /data -cf - . > aura-data.tar
docker compose exec -T redis sh -c 'redis-cli save >/dev/null && tar -C /data -cf - .' > aura-redis.tar
```

To restore into an empty install, with the same `.env`:

```bash
docker compose up -d --wait db
docker compose exec -T db pg_restore -U aura -d aura < aura.dump
docker compose run --rm -T --no-deps api_gateway tar -C /data -xf - < aura-data.tar
docker compose run --rm -T --no-deps redis tar -C /data -xf - < aura-redis.tar
docker compose up -d --build
```

### Option A2 — Helm on managed Kubernetes (scale)

```bash
kubectl create namespace aura

# Secrets live in a K8s Secret you create out-of-band (sops / sealed-secrets /
# external-secrets). The chart references it by name (envSecretName: aura-secrets).
kubectl create secret generic aura-secrets -n aura \
  --from-literal=SECRET_KEY=$(python -c "import secrets;print(secrets.token_hex(32))") \
  --from-literal=AURA_SIGNING_PRIVATE_KEY_HEX=$(python -c "import os;print(os.urandom(32).hex())") \
  --from-literal=AURA_PII_TOKEN_KEY=$(python -c "import os;print(os.urandom(32).hex())") \
  --from-literal=GROQ_API_KEY=... \
  --from-literal=DATABASE_URL='postgresql+asyncpg://USER:PASS@your-managed-pg:5432/aura'

helm install aura ./deploy/helm/aura -n aura \
  --set image.backend.repository=ghcr.io/your-org/aura-backend \
  --set image.frontend.repository=ghcr.io/your-org/aura-frontend \
  --set image.backend.tag=$(git rev-parse --short HEAD) \
  --set image.frontend.tag=$(git rev-parse --short HEAD) \
  -f values.cloud.yaml
```

`values.cloud.yaml` overlay:

```yaml
env:
  AURA_LLM_PROVIDER: groq      # cloud API; key comes from the secret
ingress:
  enabled: true
  className: nginx
  host: aura.your-company.com
  annotations:
    cert-manager.io/cluster-issuer: letsencrypt-prod
  tls:
    enabled: true
    secretName: aura-tls
autoscaling:
  enabled: true
  minReplicas: 2
  maxReplicas: 10
```

> Use an **external managed Postgres** (Neon, RDS, Cloud SQL) via `DATABASE_URL`
> in the secret — keep `persistence.enabled: false`. The chart's optional `persistence`
> PVC is only for an embedded store, which production should not use.
>
> **Uploads:** the chart provisions a durable per-tenant uploads PVC by default
> (`uploads.enabled: true`, mounted on `api_gateway` at `/data/uploads`). It is
> `ReadWriteOnce`, so with the default 2 gateway replicas both pods must land on
> one node. To scale the gateway across nodes, set `uploads.accessModes:
> [ReadWriteMany]` with an RWX storage class, run `backendServices.api_gateway.replicas: 1`,
> or use object storage (S45 — see [Object storage](#object-storage-multi-node-scale) below).

The chart's default `values.env` pins `ENVIRONMENT=production`,
`AURA_AUTH_MODE=password`, and `AURA_JWT_ENABLED=true`, but not the request record or
the browser origins, so the pods refuse to start until you set `audit.enabled=true` and
`env.CORS_ALLOWED_ORIGINS` (BUG-673).

---

## Target B — Semi-cloud / hybrid

The AURA app runs in your cloud (or a customer DMZ), but **inference stays under
the customer's control**: AURA calls a customer-hosted OpenAI-compatible
endpoint (vLLM, LM Studio, Azure OpenAI, an existing internal LLM gateway, or an
on-prem inference box). No prompt/data leaves the customer boundary for the LLM.

Deploy exactly as in Target A (Compose or Helm) — only the LLM wiring and egress
change.

**Compose** — in `.env`:

```dotenv
AURA_LLM_PROVIDER=openai
OPENAI_BASE_URL=https://llm.customer.internal/v1   # their OpenAI-compatible endpoint
# OPENAI_API_KEY=...        # only if their endpoint requires one
OPENAI_MODEL=their-served-model-name
```

**Helm** — `values.hybrid.yaml`:

```yaml
env:
  AURA_LLM_PROVIDER: openai
  OPENAI_BASE_URL: https://llm.customer.internal/v1
  OPENAI_MODEL: their-served-model-name
networkPolicy:
  enabled: true
  allowAllEgress: false
  egressAllowedCIDRs:
    - cidr: 10.50.0.0/24        # the customer LLM endpoint
    - cidr: 10.60.0.0/24        # managed Postgres, if external
```

Put `OPENAI_API_KEY` in the secret (`aura-secrets`) only if the endpoint needs
one. Data-of-record can also stay customer-managed: point `DATABASE_URL` at
their Postgres. This is the "their model + their data, our app" posture.

---

## Target C — On-prem / air-gapped

Everything inside the customer network, **no egress**: local Postgres, local
inference via Ollama, locked-down networking. Cloud keys are not used.

### Prerequisites — get the images into the airgap

There is no registry pull inside the airgap, so transfer everything as tarballs.
The published `aura-backend` / `aura-frontend` images (from the CD pipeline) plus
the third-party images:

```bash
# on a connected machine
docker save ghcr.io/your-org/aura-backend:TAG ghcr.io/your-org/aura-frontend:TAG \
            postgres:16 ollama/ollama:latest -o aura-images.tar
# move aura-images.tar across the boundary, then on the air-gapped host:
docker load -i aura-images.tar
```

Because `docker-compose.prod.yml` *builds* the backend/frontend from source, an
air-gapped host should reference the loaded images instead of rebuilding — add a
small `docker-compose.images.yml` overlay that sets `image:` (and an empty
`build: {}`) for `api_gateway`, the other backends, and `frontend`, pointing at
the tags you loaded. (Alternatively, mirror the published images into an internal
registry and reference that.) The model weights must also be local — see the
`ollama pull` step below.

### Option C1 — Compose with a bundled Ollama service

The shipped compose files have no Ollama service; add this small overlay
`docker-compose.ollama.yml`:

```yaml
services:
  ollama:
    image: ollama/ollama:latest
    restart: unless-stopped
    volumes:
      - ollama-models:/root/.ollama
    # no ports needed — reached over the internal aura-network as http://ollama:11434

volumes:
  ollama-models:
```

`.env`:

```dotenv
AURA_LLM_PROVIDER=ollama
OLLAMA_BASE_URL=http://ollama:11434
OLLAMA_MODEL=llama3.1
# OLLAMA_NUM_CTX=8192   # default; AURA caps the context so the model loads on
#                       # constrained boxes (Ollama otherwise opens a model at its
#                       # full 128k window and the KV cache OOMs). Lower to 4096/2048
#                       # on small/edge hardware; raise on a big GPU box.
```

Bring it up with all three files:

```bash
docker compose \
  -f docker-compose.yml \
  -f docker-compose.prod.yml \
  -f docker-compose.ollama.yml up -d
# load the model into the running Ollama (first boot only):
docker compose exec ollama ollama pull llama3.1
```

Postgres runs in-stack on the durable `aura-pgdata` volume — nothing leaves the
host.

### Option C2 — Helm with in-cluster Ollama

The chart does not bundle an LLM engine; run Ollama as its own in-cluster
workload (e.g. the community `otwld/ollama-helm` chart, or a plain
Deployment + Service + PVC for the model weights) and point AURA at its Service.

`values.airgap.yaml`:

```yaml
env:
  AURA_LLM_PROVIDER: ollama
  OLLAMA_BASE_URL: http://ollama.aura.svc.cluster.local:11434
  OLLAMA_MODEL: llama3.1
networkPolicy:
  enabled: true
  allowAllEgress: false        # zero external egress
  egressAllowedCIDRs: []       # in-cluster traffic only (DNS/Postgres/Ollama)
ingress:
  enabled: true                # internal hostname only, no public DNS
  className: nginx
  host: aura.internal
```

Use an on-prem/internal Postgres via `DATABASE_URL` in the secret, or the
chart's PVC-backed embedded store if no Postgres is available on site.

---

## UASR self-healing — single-node vs. distributed (horizontal scale)

The UASR self-healing service (`uasr_service`, port 8009) runs in one of two
modes, selected entirely by environment — the same image, no code change:

| Axis | Default (single node) | Distributed (fleet) |
|------|-----------------------|---------------------|
| Detector state | `UASR_STATE_BACKEND=memory` — per-pod, in-process | `UASR_STATE_BACKEND=redis` — shared in Redis, any replica serves any source |
| Repair admission | `UASR_REPAIR_BACKEND=local` — per-process concurrency cap | `UASR_REPAIR_BACKEND=distributed` — fleet-wide cap + crash-safe leases |
| Replicas | 1 (state would fragment across pods) | N (safe — state and admission are shared) |
| Redis | not required | required |

**Why the split matters:** detector baselines live *with* the pod in memory
mode, so a second replica would see cold-start misses for sources its peer
already learned, and each pod would independently flood the shared synthesis/
validation backend with recoveries. Redis mode fixes both — shared baselines
(the cross-replica cold-miss fix) and one global repair budget regardless of
replica count.

**Compose** — the bundled `redis` service and the distributed env are already
wired in `docker-compose.yml` / `docker-compose.prod.yml`. Scale out with:

```bash
docker compose up -d --scale uasr_service=4
# every replica shares state via redis://redis:6379/0 and a global
# UASR_REPAIR_MAX_GLOBAL_CONCURRENT=8 recovery budget
```

**Helm** — flip one switch; the chart deploys Redis, injects the UASR
distributed env, opens the NetworkPolicy path to Redis, and (with autoscaling
on) attaches an HPA to `uasr_service`:

```bash
helm upgrade --install aura deploy/helm/aura \
  --set redis.enabled=true \
  --set backendServices.uasr_service.replicas=3 \
  --set autoscaling.enabled=true \
  --set backendServices.uasr_service.autoscaling.enabled=true
```

For production at scale, prefer a managed/HA Redis over the bundled single pod:
leave `redis.enabled=false` and add the `UASR_*` vars (below) to `env` with your
external `UASR_REDIS_URL`.

**Tuning knobs** (all optional, sane defaults):

```dotenv
UASR_STATE_BACKEND=redis                 # memory | redis
UASR_REPAIR_BACKEND=distributed          # local | distributed | none
UASR_REDIS_URL=redis://redis:6379/0
UASR_REPAIR_MAX_GLOBAL_CONCURRENT=8      # fleet-wide concurrent recoveries
UASR_REPAIR_MAX_CONCURRENT=4             # per-process cap (local mode)
UASR_STATE_TTL_SECONDS=                  # optional Redis key TTL (blank = no expiry)
UASR_STATE_CAPACITY=                     # optional LRU cap (memory mode, blank = unbounded)
UASR_MAPEK_ENABLED=true                  # run the autonomous MAPE-K control loop
UASR_NUMERIC_SEMANTICS=false             # analyse numeric/unit drift (report only)
UASR_NUMERIC_AUTO_HEAL=false             # repair drifted VALUES in flight
UASR_USE_MARTINGALE_DETECTOR=false       # Wasserstein-Martingale drift detector (S18.1)
UASR_USE_SHIM_ROUTER=false               # canary traffic-split shim deploy, not pause/resume (S18.1c)
UASR_USE_CAUSAL_RL_EVALUATOR=false       # pick the shim with best counterfactual expected-improvement (S18.1b)
UASR_POST_HEAL_VALIDATION_BATCHES=0      # 0=off; N>0 auto-reverts a shim still failing after N batches
UASR_APPROVAL_TIMEOUT_SECONDS=0          # 0=off; N>0 auto-escalates a PENDING_APPROVAL held longer than N seconds
UASR_REPAIR_MAX_PER_SOURCE=0             # 0=off; N>0 caps one source's concurrent repairs (local per-process, or fleet-wide under distributed)
UASR_CORRELATION_WINDOW_SECONDS=0        # 0=off; N>0 checks for N+ sources drifting within N seconds
UASR_CORRELATION_MIN_SOURCES=3           # distinct sources required to call it a correlated incident
UASR_CORRELATION_AUTO_HEAL=false         # borrow a correlated sibling's DEPLOYED shim on this source's own failure
```

`UASR_NUMERIC_AUTO_HEAL` is the only knob that lets the loop rewrite data rather
than report on it, so it ships off. Turning it on implies `UASR_NUMERIC_SEMANTICS`
— the healer shares the analyzer's baselines, and enabling the healer alone would
silently heal nothing. Both resolved values appear in the
payload of `GET /uasr/deployment` as `numeric_semantics` and `numeric_auto_heal`,
so a deployment can be checked rather than assumed.

The three S18.1 flags each shipped independently tested but, before this,
had no environment binding at all — a deployment couldn't turn any of them
on without a code change (the same class of gap `UASR_NUMERIC_*` closed
above). Unlike the numeric pair, they don't share a baseline, so each
resolves independently: enabling the martingale detector doesn't imply the
shim router or the causal-RL evaluator. All three surface on
`GET /uasr/deployment` as `martingale_detector`, `shim_router`, and
`causal_rl_evaluator`.

`UASR_POST_HEAL_VALIDATION_BATCHES` closes a different gap: even with
auto-heal on, nothing previously re-checked whether a deployed shim actually
worked. When set > 0, the recovery loop re-runs drift detection on the next N
batches after an auto-deploy; if the SAME drift_type is still firing after N
batches, the shim reverts automatically (the same in-memory path
`POST /uasr/rollback` uses) instead of staying silently permanent. v1 scope:
only watches shims the loop deployed itself — a human-approved shim (S41) was
already vetted by a person and isn't re-validated. Off by default (`0`), and
surfaces on `GET /uasr/deployment` as `post_heal_validation_batches`.

`UASR_APPROVAL_TIMEOUT_SECONDS` closes a gap in S41 itself: a
`PENDING_APPROVAL` recovery previously waited forever if no human acted —
the human-in-the-loop guarantee had no floor. When set > 0, a background
reaper (started in the lifespan, polling every 30s) escalates any recovery
held past the timeout to `ESCALATED` — the exact same transition
`POST /uasr/recovery/{id}/reject` already performs, so a queue UI needs no
new state to render. Off by default (`0`), surfaced on `GET /uasr/deployment`
as `approval_timeout_seconds`.

`UASR_REPAIR_MAX_PER_SOURCE` closes a fairness gap: `UASR_REPAIR_MAX_CONCURRENT`
(local) / `UASR_REPAIR_MAX_GLOBAL_CONCURRENT` (distributed) bound total
concurrency but not *whose* repairs fill those slots — one source's backlog
of LOW-severity repairs can occupy every slot and starve a CRITICAL repair
from a different source that hasn't arrived yet, even though admission is
otherwise priority-ordered. When set > 0, both backends skip (not discard) an
item whose source is already at its cap and admit the next eligible item
instead, so other sources keep making progress. Same env var, same meaning,
regardless of backend: under `local` the cap is per-process; under
`distributed` it's tracked fleet-wide in a Redis hash (`{namespace}:
active_by_source`), decremented on release and on crash-lease reclamation
alike, so a source's repairs spread across multiple nodes still can't
collectively exceed the cap. Off by default (`0`), surfaced on
`GET /uasr/deployment` as `repair_max_per_source`.

**Cross-source drift correlation** (`UASR_CORRELATION_WINDOW_SECONDS`,
`UASR_CORRELATION_MIN_SOURCES`) closes the last gap in the self-healing
analysis: each source's drift was analyzed in isolation, with no signal for
"these N sources drifted together — this looks like one upstream incident,"
the pattern a human data engineer would spot first by eyeballing
timestamps. When `UASR_CORRELATION_WINDOW_SECONDS` is set > 0, every
recovery attempt (via `/uasr/ingest`, `/uasr/heal`, or the Kafka MAPE-K
worker — all three share one `HealingMetricTracker`) checks whether
`UASR_CORRELATION_MIN_SOURCES` (default 3) or more *distinct* sources have
attempted recovery within the window; if so it logs a warning once per
distinct incident (not once per event) and the same signal is queryable
on-demand via `GET /uasr/correlation`.

**Report-only, not causal inference.** AURA has no source-to-source
lineage/topology model anywhere, so this cannot distinguish "shared
upstream outage" from coincidence (e.g. several sources sharing a batch
schedule). It is a time-window heuristic that surfaces a pattern for a
human to investigate — validate whether the flagged sources actually share
an upstream producer, database, or schema change before acting on it. Also
only sees events that cleared the severity gate and triggered a recovery
*attempt*; sub-threshold drift is invisible to it, same boundary the Hᵤ
score already lives with. Off by default (`0`), surfaced on
`GET /uasr/deployment` as `correlation_window_seconds` /
`correlation_min_sources`.

`UASR_CORRELATION_AUTO_HEAL` is the one knob in this list that acts rather
than only reports: when a source's own recovery FAILS, it checks whether a
correlated sibling source already has a DEPLOYED shim for the *same*
drift_type and, if so, tries that shim against the failing source's own
batch — through the identical sandbox-validation path any generated shim
goes through (`RecoveryLoop.run_with_candidate_shim`). A borrowed shim that
doesn't validate against this source's data is discarded, never
force-deployed. The borrowed shim is tagged
`generation_method="cross_source_borrowed"` (not `"template"`), so the
existing S41 risk gate holds it for human approval under
`UASR_RISK_TIERED=true` with zero new approval logic — extrapolating a fix
across sources is exactly the kind of decision that gate exists to catch.
Enabling `UASR_CORRELATION_AUTO_HEAL` alone promotes
`UASR_CORRELATION_WINDOW_SECONDS` to 30s if no window was set (same
"auto implies the base channel" precedent as `UASR_NUMERIC_AUTO_HEAL`) —
otherwise it would build a heal path nothing ever reaches. **Scope
boundary:** covers `/uasr/ingest` and `/uasr/heal` only; the Kafka MAPE-K
worker does not fan out cross-source heals in this release (it also
doesn't persist `RecoveryRecord` to the DB at all today — a pre-existing
gap, not something this feature fixes) — deferred as a follow-up rather
than bundled here. Off by default (`false`), surfaced on
`GET /uasr/deployment` as `correlation_auto_heal`.

Confirm the active mode at runtime — `GET /uasr/deployment` on port 8009 reports
`state_backend`, `repair_backend`, and `node_id`, so a fleet's replicas are
individually identifiable. (`/health` only reports dependency probes; it has never
carried the deployment mode.)

---

## Object storage (multi-node scale)

The default upload path writes CSVs to a local volume (`ReadWriteOnce`), which
limits the gateway to one node when using multiple replicas. To make the gateway
fully stateless and scale across nodes, switch to an S3-compatible store (S45):

**Compose** — in `.env`:

```dotenv
AURA_STORAGE_BACKEND=s3
AURA_S3_BUCKET=aura-uploads
AURA_S3_ENDPOINT_URL=          # blank for AWS; set for R2/MinIO/on-prem
AURA_S3_REGION=us-east-1
AURA_S3_ACCESS_KEY_ID=...
AURA_S3_SECRET_ACCESS_KEY=...
AURA_S3_URL_STYLE=path         # path for MinIO; vhost for AWS S3
AURA_S3_USE_SSL=true
```

**Helm** — `values.s3.yaml`:

```yaml
env:
  AURA_STORAGE_BACKEND: s3
  AURA_S3_BUCKET: aura-uploads
  AURA_S3_ENDPOINT_URL: ""      # blank for AWS
  AURA_S3_REGION: us-east-1
  AURA_S3_URL_STYLE: path
  AURA_S3_USE_SSL: "true"
uploads:
  enabled: false                # no PVC needed — object storage is the durable store
```

Add `AURA_S3_ACCESS_KEY_ID` / `AURA_S3_SECRET_ACCESS_KEY` to `aura-secrets` (not
values.yaml). The AURA image bundles the DuckDB `httpfs` extension at build time, so
`LOAD httpfs` works with no outbound network call — including air-gapped environments
with an in-cluster or on-host MinIO (`AURA_S3_ENDPOINT_URL=http://minio:9000`).

---

## Verify any deployment

On the machine itself (`pip install requests` for the script). The script goes through the
web server, as a browser does; if you changed `AURA_WEB_PORT`, use that address.

1. **Health:** every backend exposes `/health`; the gateway's is
   `http://localhost:8000/health`.
2. **Core flows on the real backing store:** register, login, uploads up to 23 MB, that a
   second tenant sees none of it, an audit that ends in a signed certificate, a batch
   repaired by UASR (amounts sent as text) with its signed receipt, and an ETL job.

   ```bash
   AURA_BASE=http://localhost python aurabackend/tests/smoke_postgres.py --skip-chat --keep made.json
   # drop --skip-chat once the LLM mode is wired to exercise chat→SQL end to end
   ```

3. **Durability:** replace every container, then look for what step 2 made. The
   certificate must still verify, the ETL job's file must still download and UASR must
   still know the baseline.

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.prod.yml down      # without -v, which deletes the data
   docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --wait
   AURA_BASE=http://localhost python aurabackend/tests/smoke_postgres.py --kept made.json
   ```

## See also

- `aurabackend/.env.prod.example` — every prod var, with generation guidance.
- `deploy/helm/aura/README.md` — chart options (HPA, PDB, NetworkPolicy, PVC,
  ServiceMonitor, the TRAIGA audit WORM shipper + chain verifier).
- `ENTERPRISE.md` — reference topology, sizing guidance, and the Sec-7
  production go-live checklist (PII masking, rate limits, audit, TLS).
- `docs/SAAS_ROADMAP.md` — the broader productionization roadmap.
