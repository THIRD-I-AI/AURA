<div align="center">

# AURA

### Data work you can check

**Ask questions of your data in plain English, have every batch a pipeline loads checked, and test
whether one thing caused another. Each result shows the query, the repair or the method behind it.**

[![CI](https://github.com/THIRD-I-AI/AURA/actions/workflows/ci.yml/badge.svg)](https://github.com/THIRD-I-AI/AURA/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![React 19](https://img.shields.io/badge/react-19-61dafb)

</div>

AURA does the work of three roles in one app. The **analyst** asks a question and gets SQL that ran, its
rows and a chart. The **engineer's** pipelines have each batch compared with its source's own history, and
repaired only where the batch proves the repair. The **scientist's** causal tests come with checks that try
to break them, and end in a signed certificate anyone can verify. It is a FastAPI backend behind one API
gateway, with a React app in front.

> **Read this first.** This README aims to be accurate rather than flattering. Several capabilities
> below are real and verified end-to-end; several are partial and marked as such. The
> [Status at a glance](#status-at-a-glance) table is the honest summary — the feature sections assume
> you have read it.

---

## Status at a glance

| Capability | State | What that actually means |
|---|---|---|
| NL → SQL chat over your uploads | ✅ Working | Executed on DuckDB, returns the SQL, its rows, a chart and a narrative. A second calculation in pandas (DPC) works the answer out again and says `verified`, `mismatch` or `skipped`; `AURA_DPC_CHAT_ENABLED=0` turns it off. |
| Causal / counterfactual engine | ✅ Working | More than one estimator for each audit, refuters and E-value sensitivity; results replay byte-for-byte. Without `econml` installed, `double_ml` runs as plain linear regression and its estimate says `degraded: true`. |
| Forensic financial audit (PCAOB-aligned) | ✅ Working | Benford / three-way match / expectation analytics; signed AS-1215 completion doc. |
| Signed, tamper-evident audit ledger | ✅ Working | Hash chain + Merkle root; `/audit/ledger/verify` returns an `ok` flag the UI trusts. |
| Public certificate verification | ✅ Working | Anyone can verify a signed certificate by hash without an account. |
| Drift **detection** (UASR) | ✅ Working | Schema, statistical and semantic drift, on every batch that a pipeline, an ETL job or a stream loads. |
| Drift **repair** (UASR) | ✅ Working, for what a batch proves | Four repairs, each applied only when the batch's own values prove it. Rows no proof covers are held back with the reason and never written; repeated ids and extra empty cells are reported. In the seeded benchmark: no wrong repair in 10,857 repaired batches, and about half the faults on public datasets come back right on their own. See [Self-healing](#self-healing-what-is-and-is-not-automatic). |
| Multi-tenant isolation | 🟡 Partial | Enforced on uploads, files, query history, workspaces, semantic models, synthetic jobs, collab rooms, streaming topics, HITL decisions. **Not** on several metadata tables, and JWT/tenant enforcement itself is off by default outside a recognized production environment — see [Tenancy](#tenancy-exactly-what-is-scoped). |
| Human-in-the-loop approval queues | ✅ Working | Exception queue: decisions are signed and kept. Healing Queue: repairs no batch can prove wait for a person. A decision on a change of unit goes into the audit ledger; one on a repair AURA only guesses is stored with who made it, but **not signed**. A separate, older job-approval REST pair (`/jobs/{id}/approve|cancel`) always 404s — kept only so the published OpenAPI contract stays valid, and approves nothing. |
| Deployment | 🟡 Single-node | Runs live on one small EC2 instance via `deploy/aws-free-tier/`: the gateway, UASR, the frontend and Caddy. The gateway opens database connections and runs the schedules of saved queries itself; the other services are not there, and no screen needs them. No HA, no autoscaling, single uvicorn worker. |
| Backups | ✅ Nightly on the live server | `deploy/aws-free-tier/backup.sh` runs from cron, copies the backup off the box to S3, and `/health` reports when the last good one is too old. A new server needs the cron line added by hand: see that folder's README. |

<details>
<summary><b>Known gaps we are not papering over</b></summary>

- **Tenant columns are missing on some metadata tables** (`data_sources`, `documents`,
  `document_embeddings`, `schema_columns`, `dar_insights`). Reads over those tables are not
  tenant-filtered. `semantic_models` and `dataset_profiles` had the same defect and are now scoped.
- **The internal pub/sub bus carries every tenant's events.** `webhook_dispatcher` listens to all of them
  and delivers each only to webhooks of the workspace it belongs to; the bus itself does not enforce that.
- **One uvicorn worker.** Any blocking call inside an async handler stalls every concurrent request.
  Blocking work is offloaded with `asyncio.to_thread`, but that is a discipline, not an enforced
  boundary.
- **A decision on a guessed repair in the Healing Queue leaves no signed record.** It is stored with who made it,
  but is neither signed nor in the audit ledger. A decision on a change of unit is in the ledger.
- **The Helm chart does not start with its default values** (BUG-673), and it keeps no volume for UASR's
  receipt keys, certificates, or what streams and pipelines write. The live single-node stack and
  `docker-compose.prod.yml` keep all of these.
- **JWT/audit/auth-mode enforcement is off by default outside a recognized production environment.**
  `config.py`'s production check is an inverted allowlist (only explicit dev/test/local/demo names
  count as non-production); anything else is treated as production and hard-fails startup if these
  are off. Outside that, all default off/insecure, and `metadata_store`'s workspace resolution falls
  back to a client-supplied `X-Workspace-Id` header whenever JWT hasn't populated `request.state.user`.
- **PII masking middleware is implemented but not wired into the shared service factory**
  (`shared/service_factory.py::create_service()`) that every microservice's middleware stack is built
  from — it does not run on the standard request/response path.

</details>

---

## Table of contents

- [Status at a glance](#status-at-a-glance)
- [Why it exists](#why-it-exists)
- [Features](#features)
- [Architecture](#architecture)
- [Services and ports](#services-and-ports)
- [How a query flows end-to-end](#how-a-query-flows-end-to-end)
- [Self-healing: what is and is not automatic](#self-healing-what-is-and-is-not-automatic)
- [Tenancy: exactly what is scoped](#tenancy-exactly-what-is-scoped)
- [Quickstart](#quickstart)
- [Auth model](#auth-model)
- [Repository layout](#repository-layout)
- [Testing](#testing)
- [Further reading](#further-reading)

---

## Why it exists

Most "chat with your data" tools trust an LLM's SQL because it parses, produce answers nobody can
reconstruct later, and break the moment an upstream column is renamed. AURA attacks those three
failure modes directly:

1. **Checked, not merely generated.** Generated SQL runs on a real engine (DuckDB), and where it can, a second
   calculation in pandas works out the same answer from the same tables. The reply says whether the two
   agree. A causal estimate comes from more than one method and faces checks that try to break it.
2. **Audits and repairs leave a signed record.** An audit serializes to canonical JSON, is hashed (SHA-256)
   and signed (ED25519), and joins a hash-chained ledger with a Merkle root. Every batch UASR heals returns
   a signed receipt. Someone who does not trust you can verify either. Chat answers are not signed.
3. **Drift is caught before the data lands.** Each batch is compared with its source's own history before
   your steps run. What the batch proves is repaired; the rest is held with the reason
   ([below](#self-healing-what-is-and-is-not-automatic)).

The platform ships as one authenticated web app — the **Workbench cockpit** — plus a public audit
front door where anyone can verify a signed certificate by its hash.

---

## Features

<details open>
<summary><b>Analytics — the data-analyst role</b></summary>

- **NL → SQL commander.** `POST /api/v1/chat` classifies intent (conversation / SQL / pipeline /
  audit), builds a live schema context from your uploaded datasets, generates SQL through an LLM,
  executes it on DuckDB, and returns rows plus a chart suggestion and narrative.
- **Agentic streaming variant.** `POST /api/v1/chat/stream` (behind `AURA_COMMANDER_ENABLED`) runs the
  same capability as a tool-calling loop over Server-Sent Events, emitting typed `tool_call` /
  `tool_result` / `text` / `error` frames the cockpit renders live.
- **Dashboards, saved queries, schedules, share links, lineage** (sqlglot), and LLM cost/token
  accounting.

</details>

<details>
<summary><b>Causal + forensic audit — the data-scientist role</b></summary>

- **Counterfactual engine** — an audit of your own file (`POST /api/v1/counterfactual/audit`) estimates with
  double ML, TMLE and, if you name an instrument, IV-2SLS; a whole causal question
  (`POST /api/v1/counterfactual/jobs`) with linear regression, IPW, PSM and double ML. Both add refuters,
  E-value sensitivity analysis, an adversarial critic if an AI model is set up, and one canonical significance
  verdict. Deterministic per-method seeding makes a run replayable byte-for-byte.
- **Forensic financial audit** (`POST /api/v1/counterfactual/audit/financial`, plus a one-click
  `.../financial/demo`) — Benford first-digit and duplicate/round-number detection (AS 2401),
  three-way match and segregation-of-duties (AS 2201), and expectation/outlier analytics (AS 2305).
  Emits findings and a signed AS-1215 completion document.
- **Human-in-the-loop exception queue.** Findings needing review land in a queue where approve/reject
  decisions are themselves signed and WORM-persisted.
- **Ledger verification.** `GET /api/v1/counterfactual/audit/ledger/verify` returns record count,
  Merkle root, and an `ok` integrity flag. The cockpit degrades honestly to `LEDGER CHAIN BROKEN` when
  verification fails — it does not hide a broken chain.

</details>

<details>
<summary><b>Pipelines + ingestion — the data-engineer role</b></summary>

- **Batch ETL** (`/api/v1/etl/*`, `/api/v1/pipeline/*`) and **windowed streaming**
  (`/api/v1/streaming/*`) pipeline builders, including construction from a natural-language
  instruction, with sources/sinks/transforms rendered from backend schemas.
- **Connectors** for PostgreSQL, MySQL, BigQuery, and DuckDB behind a registry the UI renders
  generically; optional Kafka source and HMAC-signed inbound/outbound webhooks.
- **A heal step on every load.** Each source's rows go through UASR before the first transform. Rows it holds
  go to the pipeline's own quarantine table with the reason — see the dedicated section below.
- **The same check for pipelines outside AURA.** `POST /api/v1/uasr/heal`, or the Python client in
  `uasr_sdk/` — [`docs/UASR_QUICKSTART.md`](docs/UASR_QUICKSTART.md).

</details>

---

## Architecture

Every microservice is built through one `create_service()` chassis
(`aurabackend/shared/service_factory.py`), which uniformly wires CORS, rate limiting, optional
JWT/API-key middleware, request-ID tracing, security headers, an optional TRAIGA audit-log middleware,
Prometheus metrics, optional OpenTelemetry, and a standard `GET /health`. **The frontend talks only to
the API gateway**, which mounts every domain router under `/api/v1` and aggregates per-service health
at `/system/health`.

Several capabilities described as "services" run **in-process inside the gateway** rather than as
separate uvicorn processes: the counterfactual/financial-audit engine, the agentic chat/commander loop
(`agents/`), the ETL/streaming pipeline engines (`pipeline/`), and the evolution engine
(`evolution/`). Do not add a network hop to reach them.

```mermaid
flowchart TB
    USER["Browser · curl · Python SDK"]
    FE["Frontend — React 19 + Vite (:5173)<br/>Workbench cockpit · Terminal · public audit front door"]
    GW["API Gateway (:8000)<br/>/api/v1 routers · JWT auth · SSE · /system/health<br/>IN-PROCESS: counterfactual + financial audit,<br/>commander agents, ETL/streaming engines, evolution"]

    USER --> FE --> GW

    subgraph SVCS["Backend microservices"]
        CG["Code Generation (:8001)<br/>NL plan-step to SQL via llm_provider"]
        CONN["Connectors / Vault (:8002)<br/>PostgreSQL · MySQL · BigQuery · DuckDB"]
        SBX["Execution Sandbox (:8003)<br/>isolated SQL execution"]
        SCH["Scheduler (:8004)<br/>distributed job queue"]
        INS["Insights (:8005)<br/>charts + narratives"]
        ORCH["Orchestration (:8006)<br/>generator ⇄ critic agent loop"]
        MET["Metadata Store (:8007)<br/>users + schema catalog"]
        UASR["UASR (:8009)<br/>MAPE-K self-healing worker"]
    end

    GW --> CG
    GW --> CONN
    GW --> SBX
    GW --> SCH
    GW --> INS
    GW --> ORCH
    GW --> MET
    GW --> UASR

    PG[("PostgreSQL — aura_vault<br/>(SQLite for gateway/scheduler/metadata in dev)")]
    DUCK[("DuckDB<br/>per-tenant analytics lake / query execution")]
    LLM["LLM providers<br/>Groq · Gemini · Ollama · OpenAI"]

    GW -.-> PG
    GW -.-> DUCK
    CONN -.-> PG
    SBX -.-> DUCK
    CG -.-> LLM
    ORCH -.-> LLM
    GW -.-> LLM
```

### Services and ports

Canonical ports are below. **Local dev may differ:** `aurabackend/start_all.ps1` moves the gateway to
**8010** and code-gen to **8011** when another daemon holds 8000/8001. The frontend CSP allows
`connect-src` to `:8000` and `:8010` only, so the gateway must be on one of those two.

| Service | Port | Uvicorn target | Responsibility |
|---|---|---|---|
| **API Gateway** | 8000 (8010 local) | `api_gateway.main:app` | Single entry point. Mounts every `/api/v1` router. Runs the audit engine and commander agents in-process. Aggregates `/system/health`; broadcasts SSE. |
| **Code Generation** | 8001 (8011 local) | `code_generation_service.main:code_gen_app` | Plan step to SQL via `shared/llm_provider`; fails loud (503/502) when no LLM is configured. |
| **Connectors / Vault** | 8002 | `connectors.main:app` | External data-source connections + connector registry. Reported as `database_service` in health. |
| **Execution Sandbox** | 8003 | `execution_sandbox_service.main:execution_app` | Isolated SQL execution. |
| **Scheduler** | 8004 | `scheduler_service.main:scheduler_app` | Distributed job queue / cron schedules for saved queries and pipelines. |
| **Insights** | 8005 | `insights_service.main:app` | Insights, chart specs, and narratives from query results. |
| **Orchestration** | 8006 | `orchestration_service.main:app` | Generator ⇄ Critic agent loop (`TinyRecursiveCoordinator`, MCP tool descriptors). |
| **Metadata Store** | 8007 | `metadata_store.main:metadata_app` | Users table (auth backing store) and schema registry. |
| **UASR** | 8009 | `uasr.service:app` | MAPE-K worker: drift detection, recovery shims, `Hᵤ` healing metrics. |

`GET /system/health` polls seven of these plus itself, so a fully-up local stack reports **8 healthy
services**; orchestration (8006) is not in the roll-up. The single-node cloud deploy runs a reduced
stack (gateway, UASR, frontend, Caddy), so `/system/health` there reports only what it can reach —
expect fewer than 8.

---

## How a query flows end-to-end

Tracing a plain-English question through `aurabackend/api_gateway/routers/chat.py`:

1. **Frontend → gateway.** The cockpit calls `POST /api/v1/chat` (or streams `/chat/stream`) via
   `frontend/src/services/api.ts` with a bearer token.
2. **Schema context.** The gateway opens a per-tenant DuckDB connection, loads that workspace's
   uploaded datasets, and builds a schema context (columns, types, samples, relationships), trimmed to
   a token budget.
3. **Intent classification.** `IntentAgent` labels the message `conversation`, `sql`, `pipeline`, or
   `audit`. Conversational replies short-circuit; `pipeline` builds and saves a real ETL pipeline;
   `audit` runs the forensic auditor and returns a signed certificate.
4. **NL → SQL.** `run_orchestrator` (LangGraph) generates SQL through `shared/llm_provider`
   (Groq → Gemini → Ollama → OpenAI auto-detection with fallback and response caching).
5. **Execution and second calculation.** SQL runs on DuckDB. DPC then re-solves the question with a pandas
   expression over the same tables and compares the two results. Rows, columns, an optional chart spec, and
   a conclusion are collected into a typed response. Errors are humanized rather than leaked verbatim.
6. **Persistence + signing.** The query is recorded in tenant-scoped history. For audits, the
   completion document is built, ED25519-signed, and persisted to the ledger; `/verify/<hash>` then
   checks the signature independently of the app that produced it.

---

## Self-healing: what is and is not automatic

This is the most over-claimed idea in the category, so here is the precise state. The rules are in
[ADR-002](docs/design/ADR-002-autonomous-self-healing-pipelines.md).

**When it runs.** Every source a batch pipeline or an ETL job loads, and every micro-batch of a stream, goes
through UASR's `/uasr/heal` before any transform reads it. The first load of a source becomes its baseline.
If UASR cannot answer, nothing is written.

**What happens to a batch.**

| What arrived | What AURA does |
|---|---|
| A column under a new name | Renames it back when only case or separators differ, or when at least 99% of its values fit the missing column and no other column comes close |
| Numbers sent as text | Casts them back when every value survives the round trip; a cell that cannot (`N/A`) holds its row, and the rest load |
| Text codes sent as numbers | Writes them the way the history did (`1917` becomes `01917` again); holds a number that may have been written in two ways, and one that a float has rounded |
| Numbers that lost digits before they arrived (`12.99` as `13`, a long id rounded by a float, `01917` as `1917`) | Holds the batch and says which digits are missing: no repair can bring them back |
| A column in another unit | Restores it when exactly one power of ten fits, every value comes back exact, and at least ten values carry the digits a multiplication leaves (`1998.9999999999998`). **Dollars that switch to whole cents carry none: they are held until a person approves the repair** |
| A new column | Keeps it |
| A missing column, values far from their history, anything else | Holds the batch |
| Repeated ids, more empty cells than usual | Raises an alert and loads the rows as sent |

**Held rows are never lost and never written to the destination.** They go to the pipeline's own quarantine
table with the reason and the original row, and the run is marked `degraded`.

**After a repair**, the next three batches are checked against the baseline. If they contradict the repair it
is rolled back and not applied again for a while.

**What a person decides.** A unit change that fits but that no batch can prove, like dollars that switch to whole cents,
is proposed once per source: in the **Healing Queue**, in the result of the pipeline run, and under
`/api/v1/uasr/proposals`. A price list converted at a rate near 100 looks the same, so approve only after the sender has
confirmed the unit and the currency. Later batches are then repaired as long as they still fit. The approval ends after 90
days, with a new baseline, or when you end it, in the Healing Queue or on the result of a run.

For any other fault nothing proves, UASR writes a guess from a template and puts it in the same queue
(`/api/v1/uasr/recovery/pending|approve|reject`). It touches no data until someone approves it; then its code runs on that
source's later batches until it is rolled back.

**The record.** Every answer carries a receipt signed with ED25519 and chained into the tenant's audit ledger, or says
why it has none. A receipt holds counts, names and digests, never a cell value.

**No outside AI.** Checking and repairing use rules and statistics only. A test fails the build if UASR gains a path
to a model provider.

### How often it is right

A seeded benchmark in CI injects faults into data with known answers and compares every returned row. A change
that repairs worse, or misses more, fails the build.

| Lane | Batches with a fault | Came back right on their own | Repaired wrongly | Missed |
|---|---|---|---|---|
| Synthetic data | 7,500 | 68.3% | 0 | 0 |
| Public datasets | 8,950 | 50.2% | 0 | 569 |
| A stream over time | 935 | 78.1% | 0 | 9 |

The rest were held for a person. Most of the 569 are repeated rows on tables with no declared key. One wrong-value
case is open: in a batch that also holds a proven repair, a single value 100 times too large in a small-count
column can pass as healed (BUG-621). Your data will differ.

`docs/UASR_BENCHMARK_RESULTS.md` records an older benchmark on New York taxi trips, from when the recovery loop still
deployed its own repairs.

---

## Tenancy: exactly what is scoped

The multi-tenant `org_id` is read from the **verified JWT**, never from a request body or header.
`current_workspace_id(request)` derives the isolation key (`<tenant>::<folder>`) that data routes use.
With `AURA_JWT_ENABLED=false`, everything collapses to a shared `default` workspace — fine for
single-user dev, unsafe in production, and the production config validators hard-fail on it.

| Surface | Tenant-scoped? |
|---|---|
| Uploads / files (`data/uploads/<workspace>/`) | ✅ |
| Query history, dashboards, saved queries | ✅ |
| Workspaces, approvals, audit ledger records | ✅ |
| Semantic models (`semantic_models`) | ✅ (migration `c3e4f5a6b7c8`) |
| `data_sources`, `documents`, `document_embeddings` | ❌ no tenant column yet |
| Dataset profiles (`dataset_profiles`) | ✅ |
| `schema_columns`, `dar_insights` | ❌ no tenant column yet |
| Internal pub/sub bus | ❌ carries every tenant's events; `webhook_dispatcher` filters by workspace on delivery |

The unscoped tables are tracked work, not an oversight being hidden. Treat a multi-tenant deployment as
**not production-ready** until they carry a tenant column.

---

## Quickstart

### Option A — Docker (full stack on your machine)

```bash
cp .env.example .env          # then fill in the variable NAMES listed below
docker compose up -d          # root docker-compose.yml — gateway published on :8000
curl http://localhost:8000/system/health
```

**The single-node cloud deploy is a different stack.** `deploy/aws-free-tier/docker-compose.yml`
runs four containers (gateway, UASR, frontend, Caddy) and publishes only `80`/`443` through Caddy, so it wants a real domain and its own env file (`deploy/aws-free-tier/.env.example` — every
`AURA_*` value there is required, and `shared/config.py` refuses to boot without them). That folder
also carries `bootstrap.sh` (fresh-box provisioning), the `Caddyfile`, `backup.sh` (state snapshot) and
a restore drill. `docker-compose.prod.yml` runs every service with PostgreSQL and publishes the frontend
(80); the gateway (8000) answers on that machine only. The steps are option A1 in
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

### Option B — Local dev stack

<details open>
<summary><b>Prerequisites</b></summary>

- **Python 3.11+** in a repo-root virtualenv at `.venv` (`start_all.ps1` prefers
  `.venv/Scripts/python.exe`). On some machines `aurabackend/.venv` holds broken 0-byte stubs — use the
  repo-root one.
- **Node 20+** for the frontend.
- **A reachable PostgreSQL** (`DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`). SQLite backs
  the gateway/scheduler/metadata stores in dev.
- **An LLM key**: `GROQ_API_KEY` (default provider) or `GEMINI_API_KEY`, or point `OLLAMA_HOST` at a
  local Ollama for a fully offline model.
- `AURA_AUTH_MODE=password` for a real login; `AURA_JWT_ENABLED=true` for tenant enforcement.

Configuration is env-var driven through `aurabackend/shared/config.py`, which loads `aurabackend/.env`
then the repo-root `.env`. **Never commit secret values.** In `production`, config validators hard-fail
on open auth, the default `SECRET_KEY`, wildcard/`http` CORS, and `AURA_JWT_ENABLED=false`.

</details>

```powershell
cd aurabackend
.\start_all.ps1          # launches 9 services in separate windows
.\start_all.ps1 -Kill    # stop the stack
```

```bash
cd frontend
npm install
npm run dev              # Vite on http://localhost:5173
```

Point the frontend at the gateway with `VITE_API_URL` in `frontend/.env.local`
(`http://localhost:8000`, or `:8010` if `start_all.ps1` moved it). A POSIX `start_all.sh` also exists.

### First use

Open **http://localhost:5173**, create an account, and you land in the **`/workbench`** cockpit. Upload
a CSV/Parquet from **Files & Data**, then ask a question in **Ask AURA**. Hit
`GET /api/v1/counterfactual/audit/financial/demo` for a one-click forensic run that produces a signed
certificate you can verify at `/verify/<hash>` without logging in.

---

## Auth model

- **Login** — `POST /api/v1/auth/token`. In **password mode** it validates email + password against the
  `users` table with bcrypt and mints a JWT. In **open mode** (dev default) it issues a token for any
  `user_id` with no credential check.
- **Register** — `POST /api/v1/auth/register` creates a bcrypt-hashed user; new accounts get their own
  `org_id` (single-user tenant).
- **SSO** — optional generic OIDC (authorization-code + PKCE) covering Entra/Okta/Google/Auth0/
  Keycloak. The JWT never transits a URL; a single-use handoff code is exchanged via
  `POST /auth/oidc/exchange`.
- **Route gating** — `ProtectedRoute` guards `/workbench` and `/app/terminal`. The other pages open without an
  account, and `/verify/:hash` works without one, so anyone can verify a certificate. Running an audit
  (`/audit/*`) and reading the whole certificate (`/certificate/:hash`) need an account.
- **Upgrading an existing deployment** — `org_id` needs an Alembic migration; `create_all` only covers
  fresh databases.

---

## Repository layout

<details>
<summary><b>Expand the tree</b></summary>

```
Data-Analyst-Agent/
├─ README.md              — this file
├─ ARCHITECTURE.md        — how the parts fit together
├─ ENTERPRISE.md          — for a security review, with the go-live checklist
├─ STREAMING_FOUNDATIONS.md — math behind the streaming primitives
├─ CLAUDE.md              — shared dev conventions (sprints, branching, CI)
├─ deploy/aws-free-tier/  — compose + Caddy + bootstrap + backup for a 1-node box
├─ aurabackend/           — all backend services
│  ├─ start_all.ps1 / .sh — local launcher (9 services)
│  ├─ api_gateway/        — the gateway: main.py, routers/, persistence.py
│  ├─ code_generation_service/  — NL to SQL (LLM)
│  ├─ connectors/         — data-source connectors + registry (:8002)
│  ├─ execution_sandbox_service/ — SQL execution (:8003)
│  ├─ scheduler_service/  — distributed job queue (:8004)
│  ├─ insights_service/   — charts + narratives (:8005)
│  ├─ orchestration_service/ — generator ⇄ critic agents (:8006)
│  ├─ metadata_store/     — users + schema catalog (:8007)
│  ├─ uasr/               — MAPE-K self-healing (:8009)
│  ├─ counterfactual_service/ — causal + financial audit engine (in-process)
│  ├─ agents/             — commander tool-loop + specialists + LangGraph
│  ├─ pipeline/           — ETL + streaming pipeline engines
│  ├─ evolution/          — self-evolution engine
│  ├─ shared/             — config, service_factory, llm_provider, auth,
│  │                        signing, audit ledger, sql_identifiers, middleware
│  ├─ alembic/            — DB migrations
│  └─ tests/ tests_e2e/ tests_contract/ — pytest suites
├─ frontend/              — React 19 + Vite + Tailwind v4 + shadcn/ui
│  └─ src/
│     ├─ AppRoutes.tsx    — routes (front door, login, workbench, terminal, verify)
│     ├─ services/api.ts  — typed API client (API_BASE_URL = VITE_API_URL + /api/v1)
│     ├─ workbench/       — the primary cockpit: Workbench.tsx, panels/, viewRegistry.ts
│     ├─ terminal/        — dockview cockpit + Constellation graph
│     ├─ audit/           — public front door, certificate, verify pages
│     ├─ auth/            — AuthForm, ProtectedRoute, AuthContext, SSO callback
│     └─ components/ui-kit/ — shadcn/ui primitives (the design system)
├─ sdk/                   — hand-written aura-counterfactual SDK
├─ sdk_clients/           — auto-generated per-service typed clients
├─ uasr_sdk/              — Python client, CLI and demo for healing your own pipeline's batches
├─ scripts/               — codegen + dev helpers
└─ docs/                  — SPRINTS.md, DEPLOYMENT.md, REPO_MAP.md, INVESTOR_DEMO.md, …
```

</details>

**Tech stack** — Python 3.11+, FastAPI, Pydantic v2, SQLAlchemy + Alembic, PostgreSQL/SQLite, DuckDB,
ED25519 signing, Prometheus, optional OpenTelemetry/Sentry/Kafka. Frontend: React 19, Vite 8,
TypeScript 5.9, Tailwind v4 + shadcn/ui (`new-york`), react-router v7, dockview, React Flow, Recharts,
Vitest + Testing Library + Playwright. The frontend design system is mandatory — see
`frontend/CLAUDE.md`.

---

## Testing

**Backend** (from `aurabackend/`):

```bash
python -m ruff check --fix .
python -m pytest tests/<the_file_you_touched>.py --tb=short
```

The full suite is large — the pre-push run takes roughly 12 minutes. Run only the files you touched
while iterating and let CI run the rest. Optional-dependency tests (Postgres, dowhy/econml, faiss,
aiokafka) are gated and have dedicated CI lanes. CI's ruff ignore set is narrower than a local `--fix`
sweep; CI is the authority.

**Frontend** (from `frontend/`):

```bash
npm run build            # tsc -b && vite build — this IS the typecheck CI runs
npx eslint src --max-warnings 0
npx vitest run
```

CI must be green before merge. `CLAUDE.md` has the sprint/branch/commit conventions and the full
pre-push protocol.

---

## Further reading

- **[`docs/UASR_QUICKSTART.md`](docs/UASR_QUICKSTART.md)** — attach UASR to a pipeline of your own: modes, limits, receipts.
- **[ADR-002](docs/design/ADR-002-autonomous-self-healing-pipelines.md)** — the rules a repair must meet, and how they are measured.
- **[`ARCHITECTURE.md`](ARCHITECTURE.md)** — how the parts fit together, for people who change the code.
- **[`ENTERPRISE.md`](ENTERPRISE.md)** — what a security review asks, what is missing, and the checklist before going live.
- **`STREAMING_FOUNDATIONS.md`** — formal math behind the streaming/self-healing primitives.
- **`docs/SPRINTS.md`** — the development sprint registry.
- **`docs/DEPLOYMENT.md`** — cloud / hybrid / on-prem deployment guide.
- **`deploy/aws-free-tier/README.md`** — the single-node reference deployment.
