---
description: Backend architecture invariants — persistence lazy-init, SQL identifier quoting, in-process engines, async safety
paths:
  - "aurabackend/**"
---

# Backend Rules

## Persistence layer

- `aurabackend/api_gateway/persistence.py` owns the gateway's SQLAlchemy models,
  async engine, and session factory.
- **Lazy-init via `session_scope()`** — schema is created on first session use,
  NOT at import time and NOT solely from the FastAPI lifespan. Tests that import
  a router directly, without driving the lifespan, still get working tables.
- **Cross-router reads** of persistence-backed state go through the repository
  functions in `persistence.py`, never legacy module-attribute imports.
- **Do not drive the ASGI lifespan in tests.** `TestClient` inside a `with` block
  starts it, and the lifespan leaves non-daemon `aiosqlite` threads that block
  `threading._shutdown` — pytest then finishes its tests and hangs forever on
  exit. A bare `FastAPI()` with one router has no lifespan, and a test with two
  WebSockets needs the `with`: outside it each socket gets an event loop of its own,
  and one can wait forever for the other (BUG-732).

## Async safety

- The deployment runs **one uvicorn worker**. Anything blocking inside an async
  handler freezes every concurrent request for every tenant until it returns.
- Run blocking work with `asyncio.to_thread`. Ruff and `tests/test_code_rules.py` catch
  a query, file, HTTP or AI call written straight into an async function. They miss one
  inside a helper it calls, and plain computing such as rendering a PDF.
  `asyncio.wait_for` cannot save you: the loop cannot service its own timer while
  stuck inside a blocking sync call.
- A background task must not write through an engine bound to a different event
  loop. The write fails silently, and so does the error handler if it writes to
  the same database.
- The live gateway container has 1,100 MB of memory. Read large files and tables in
  bounded chunks.

## SQL identifiers and literals

- Names and values go into SQL through `quote_identifier` and `quote_literal` from
  `shared/sql_identifiers.py`, never between quotes of your own:
  `tests/test_code_rules.py` checks it.

## Service topology

- The counterfactual / financial-audit engine is **NOT** a separate service: its
  routes are the gateway's. Do not add a network hop to reach it.
- An audit is computed in a process of its own (`counterfactual_service/audit_worker.py`),
  never in the gateway, which does not import dowhy, econml or sklearn (BUG-733).
- Start a process with "spawn". A fork copies the running service's locks, files and
  objects without its threads, and what waits for one of those threads waits for ever.
  It also has the service's open connections: one that the service closes stays open,
  and the proxy sends requests there that nobody answers (BUG-737).
  `tests/test_code_rules.py` checks it.
- FastAPI matches routes in **declaration order**: literal paths must be declared
  before parameterized ones, or `/recovery/pending` is swallowed by
  `/recovery/{id}` and 404s.
- Proxy helpers must forward the caller's `Authorization` header and preserve the
  upstream status code. Returning `resp.json()` while dropping `resp.status_code`
  turns an upstream 401 into a browser-visible HTTP 200 with an error body.

## General discipline

- **No stubs** — ship the real implementation or don't ship the call site.
- **State traceability** — multi-step LangGraph/agent loops log deterministic
  step-by-step state so a run can be reconstructed for audit, not just its final result.
- **Idempotent data inputs** — a DB write path that can be retried or re-delivered
  (webhooks, ingestion, queue consumers) checks a dedup/idempotency key before insert.
