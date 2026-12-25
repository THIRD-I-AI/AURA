# AURA architecture

How the parts fit together, for people who change the code. What works and what does not is in the
[README](README.md), what a security review asks is in [ENTERPRISE.md](ENTERPRISE.md), and the rules a repair must
meet are in [ADR-002](docs/design/ADR-002-autonomous-self-healing-pipelines.md). Paths are relative to
`aurabackend/` unless they start with another folder of the repository.

- [One front door](#one-front-door)
- [Processes](#processes)
- [Where state lives](#where-state-lives)
- [A batch in a pipeline](#a-batch-in-a-pipeline)
- [A causal audit](#a-causal-audit)
- [What every service shares](#what-every-service-shares)
- [The frontend](#the-frontend)
- [From a commit to the live site](#from-a-commit-to-the-live-site)
- [Code that no install starts](#code-that-no-install-starts)

---

## One front door

Browsers, scripts and the Python clients talk to the gateway, `api_gateway/main.py`. It does most of the work
itself, in its own process:

- chat (`agents/`; the README follows [one question from start to end](README.md#how-a-query-flows-end-to-end))
- batch pipelines, ETL jobs and streams (`pipeline/`)
- causal and financial audits (`counterfactual_service/`, a library in spite of its name)
- database connections (`connectors/`), schedules of saved queries, accounts, files, dashboards, webhooks
  (`api_gateway/routers/`)

Only UASR, the service that checks and repairs batches, is needed beside it. That is how the live site runs.

```mermaid
flowchart LR
    USER["Browser · scripts · Python clients"] --> WEB["Web server<br/>(Caddy or nginx)"]
    WEB -- "pages" --> FE["Frontend<br/>static files"]
    WEB -- "/api, /health" --> GW["API gateway<br/>chat · pipelines · audits · connections"]
    GW -- "every batch" --> UASR["UASR<br/>checks and repairs"]
    GW -. "a few routes" .-> OTHER["The other services"]
    GW --> DB[("Databases, files, keys")]
    UASR --> DB
    GW -. "chat, sentences,<br/>an audit's critic" .-> LLM["AI provider or Ollama"]
```

## Processes

| Service | Port | Start with | Who calls it |
|---|---|---|---|
| **API gateway** | 8000 | `api_gateway.main:app` | Everybody |
| **UASR** | 8009 | `uasr.service:app` | The gateway, for every batch and for the Healing Queue; your own pipelines, through `POST /api/v1/uasr/heal` |
| Code generation | 8001 | `code_generation_service.main:code_gen_app` | The older agents (`agents/tools.py`): `/api/v1/agent/…`, and inbound webhooks that start one |
| Connectors | 8002 | `connectors.main:app` | The execution sandbox, the scheduler, the older agents, and `GET /api/v1/databases/test/{db_type}` |
| Execution sandbox | 8003 | `execution_sandbox_service.main:execution_app` | The older agents, and `POST /api/v1/execute` when it names a saved connection |
| Scheduler | 8004 | `scheduler_service.main:scheduler_app` | The older agents, and `/api/v1/scheduler/…`, for admins only |
| Insights | 8005 | `insights_service.main:app` | The older agents |
| Orchestration | 8006 | `orchestration_service.main:app` | `POST /api/v1/generate_query` |
| Metadata store | 8007 | `metadata_store.main:metadata_app` | Nobody. The gateway opens its database directly |
| Causal | 8010 | `causal_service.main:app` | `/api/v1/causal/…` |

- **Live site** (`deploy/aws-free-tier/docker-compose.yml`): the gateway, UASR, the frontend and Caddy. The agent
  routes are switched off there (`AURA_DISABLED_ROUTERS`), and the other routes that need a missing service say so.
  No screen uses them.
- **Docker Compose** (`docker-compose.yml`): all of them.
- **On your machine** (`start_all.ps1`): all but the causal service, with the gateway on 8010 and code generation on
  8011. Something else used 8000 and 8001 on the machine it was written for.
- `GET /api/v1/system/health` asks every service whose address is set, so its count depends on the install.
- **One process for the gateway, not several.** Running audits, streams, shared sessions and half-finished sign-ins
  live in its memory. Two processes answer "job not found" for each other's audits.

## Where state lives

| What | Where | Set with |
|---|---|---|
| Query history, dashboards, saved queries, connections, chat | Database | `GATEWAY_DATABASE_URL` |
| Accounts, schema catalog; UASR's repairs, proposals and drift events | Database | `METADATA_DATABASE_URL` |
| Audit ledger, written by the gateway and by UASR | Database | `AURA_LEDGER_DATABASE_URL` |
| Schedules of the scheduler service | Database | `SCHEDULER_DATABASE_URL` |
| What UASR learned about each source | Memory, SQLite or Redis | `UASR_STATE_BACKEND`, `UASR_STATE_PATH` |
| Uploads | Files, or S3 | `AURA_UPLOADS_ROOT`, `AURA_STORAGE_BACKEND` |
| What pipelines write, and the rows UASR held back from them | DuckDB and files | `AURA_PIPELINE_OUTPUT_ROOT` |
| What streams write, and their checkpoints | Files | `AURA_STREAMING_OUTPUT_ROOT`, `AURA_CHECKPOINT_DIR` |
| Signed audits | Files | `AURA_ARTIFACT_DIR` |
| Signing keys | Files | `AURA_SIGNING_KEY_DIR`, `AURA_RECEIPT_KEY_DIR` |
| Request trail | Files | `AURA_AUDIT_DIR` |
| Webhooks | Files | `AURA_WEBHOOK_DIR` |

Databases are SQLite files unless a setting names PostgreSQL. UASR forgets every source at a restart with the
default backend, memory, so an install must set another one.

A folder that is not on a volume is deleted with the container. That has lost data before (BUG-567, BUG-636,
BUG-637), so a new one needs a setting, a place on the volume and a line in `deploy/aws-free-tier/backup.sh`.

---

## A batch in a pipeline

Batch pipelines, ETL jobs and streams send every row through UASR before the first step reads it
(`pipeline/heal.py`, `pipeline/streaming/heal.py`). A preview does not: it writes nothing.

```mermaid
flowchart LR
    SRC["Rows of a source"] --> HEAL["UASR<br/>POST /uasr/heal"]
    HEAL -- "fit the source's history,<br/>or the batch proves the repair" --> STEPS["Your steps"] --> DEST["Destination"]
    HEAL -- "nothing proves a repair" --> HELD["Quarantine table,<br/>with the reason"]
    HEAL -- "a proposal" --> QUEUE["Healing Queue"] -- "a person approves" --> HEAL
```

1. **History.** The first run of a source becomes its baseline: columns, types, value ranges, share of empty cells.
2. **Detection** (`uasr/drift_detector.py`): changed columns and types, a shifted distribution (KL divergence against
   a threshold that adapts), and a changed meaning (distance between batch summaries). A fourth test for slow creep,
   a martingale on the Wasserstein distance, is optional. The math is in
   [STREAMING_FOUNDATIONS.md](STREAMING_FOUNDATIONS.md).
3. **Proof** (`prove_repairs` in `uasr/recovery_loop.py`): a rename, a type or a unit is put back only if the values
   of this batch prove it. The proofs are in `uasr/actuator_agent.py`.
4. **Three checks** (`uasr/repair_canary.py`): the next three batches must not contradict a new repair, or it is rolled
   back and blocked for that source.
5. **Everything else is held,** and the service may file a proposal, built from a template, for a person. A unit change
   that fits but that no batch can prove is proposed as well (`uasr/repair_proposals.py`). One approval covers that
   source's later batches, and each of them must still fit.
6. **A receipt** (`uasr/receipts.py`) for every answer of `/uasr/heal`, signed and added to the organisation's ledger.
   If that fails, the rows come back all the same and the answer says why it has no receipt.

UASR can also read batches from Kafka by itself, with `UASR_KAFKA_SERVERS` and `UASR_MAPEK_ENABLED=true`
(`uasr/mapek_worker.py`). No install does that today.

If UASR cannot answer, the run fails and nothing is written. The benchmark that measures all this is in
`tests/accuracy/`; a change that repairs worse fails the build.

## A causal audit

`POST /api/v1/counterfactual/audit` checks a file somebody uploaded, `POST /api/v1/counterfactual/demo/{scenario_id}`
runs an example, and `POST /api/v1/counterfactual/jobs` takes a whole causal question. All three start a job that
`GET /api/v1/counterfactual/jobs/{job_id}` reports. The first runs in a pool of processes (`AUDIT_POOL_WORKERS`, 2),
the other two in threads of the gateway.

1. **Estimates.** An own file and an example use double ML and TMLE, and instrumental variables if one is named. A
   question uses linear regression, IPW, matching and double ML. Each gets its random seed from the hash of the
   request, so a repeat gives the same bytes. `forest_dr` exists, but no route runs it.
2. **Tests that try to break them:** a random extra cause, a placebo, a subset of the data, an unobserved cause.
3. **Sensitivity:** E-value and robustness value say how strong a hidden cause would have to be.
4. **A critic,** an AI model, lists objections. It changes no number. If no model answers, the certificate says so.
5. **Verdict** (`counterfactual_service/verdict.py`): the one place that turns the numbers into a sentence.
6. **Sealing:** canonical JSON, SHA-256, ED25519 signature and a file. The JSON form is AURA's own, not RFC 8785
   (`counterfactual_service/cryptography.py`). Only the audit of an own file also gets a record in the ledger.

Anyone can check the result at `GET /api/v1/counterfactual/artifacts/{hash}/verify`. Financial audits
(`counterfactual_service/financial_report.py`) use the same signing.

---

## What every service shares

`create_service()` in `shared/service_factory.py` builds every app, so all of them have the same sign-in check, rate
limit, request id, security headers, limit on the size of a request, request trail, metrics and `/health`.

| For | Use |
|---|---|
| Names and values spliced into SQL | `shared/sql_identifiers.py`, the only quoter |
| Opening a database a user named | `shared/connector_policy.py` |
| Calling an address a user entered | `shared/ssrf.py` |
| A path a user named | `shared/safe_paths.py` |
| DuckDB for SQL from a person or a model | `shared/duckdb_factory.py` |
| An error a user will see | `shared/error_handler.py` |
| Any AI model | `shared/llm_provider.py`; never from UASR |

## The frontend

React, built to static files (`frontend/src/AppRoutes.tsx`). `/workbench` and `/app/terminal` need an account.
`/`, `/login`, `/signup` and `/verify/:hash` do not. `/audit/…` and `/certificate/:hash` open without one, but running
an audit and reading a certificate need it. Nearly all calls go through `frontend/src/services/api.ts`.

## From a commit to the live site

A pull request runs `.github/workflows/ci.yml`. After a merge into `main`, `cd.yml` builds the images for x86 and
ARM and publishes them, and the server fetches them within 15 minutes (`deploy/aws-free-tier/redeploy.sh`).
`/health` names the commit that runs. `sdk_clients/` is generated from the services' OpenAPI files, and CI fails if it
is out of date.

## Code that no install starts

`dar_service/` (research by itself) and `ingestion_service/` (ERP events) have tests, but no Compose file, chart or
start script runs them. The Helm chart in `deploy/helm/aura/` leaves out the causal service.
