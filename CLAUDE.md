# CLAUDE.md — shared conventions for the AURA codebase

Auto-loaded in every Claude Code session in this repo. Two developers (Mouni and
a collaborator) work here; this is the **shared source of truth** and supersedes
any individual Claude's local memory files.

**Context is layered — keep this file under ~150 lines.** Anything longer belongs
in one of the other two layers:

| Layer | Loads | Holds |
|---|---|---|
| this file | always | commands, execution mode, hard constraints, shared process |
| `.claude/rules/*.md` | only when you touch matching paths | `backend.md`, `frontend.md`, `testing.md`, `security.md` |
| `CLAUDE.local.md` | always, git-ignored | machine-specific overrides (local DSNs, paths) |

# 🛠️ Tech Stack & Core Commands

Python 3.11/3.12 FastAPI backend · React + Vite + Vitest frontend · SQLite in
dev and on the live site (`deploy/aws-free-tier/`), Postgres in the production
install (`docker-compose.prod.yml`) · DuckDB for analytics.

```sh
# Backend (aurabackend/). Use the repo-root .venv: aurabackend/.venv lacks pandas,
# cryptography and others, so a result from it says nothing.
cd aurabackend
../.venv/Scripts/python.exe -m pytest tests/<file>.py --tb=short   # test
../.venv/Scripts/python.exe -m ruff check . --ignore E501,E402,F401,E701,E712   # lint, as CI runs it

# Frontend (frontend/)
npm run test         # vitest run
npx eslint src --max-warnings 0   # lint, as CI runs it
npm run build        # tsc -b && vite build — this IS the typecheck CI runs
npm run dev:fresh    # vite --force; required after any branch switch

# Migrations
cd aurabackend && ../.venv/Scripts/python.exe -m alembic upgrade head
```

Full pre-push gate, tier pattern, and edge-case requirements: `.claude/rules/testing.md`.

# 🎯 Execution Mode & Workflow

1. **Say what you will do, then do it.** For anything beyond a one-line fix, state
   the approach and how you will prove it works before you start editing.
2. **Do not over-engineer.** No abstraction, interface, factory, or config knob
   that was not requested.
3. **Minimal, surgical diffs.** Do not rewrite working code. A 3-line change beats
   a rewrite that reads better.
4. **Write code and its assertions together**, so the change carries its own
   verification loop.
5. **Use a subagent only where it pays off.** Each one starts without your context
   and reads the code again. It suits a large piece that stands on its own (a search
   across many modules, a mechanical change in many files), on a cheaper model when
   the piece needs no judgment. It does not suit a few file reads, a handful of edits
   or checking your own work. Name the files in scope and the result you want, keep
   its lint and format steps to the files it touched, and read its diff yourself.

# 🛑 Hard Constraints

- Never edit files outside the current task's scope without asking.
- Never commit `.env`, secrets, keys, or production credentials.
- Never mock an external call when a local test environment exists.
- Never use `--no-verify` or otherwise bypass hooks. If a hook fails, fix the cause.
- **Stage explicit paths**, not `git add -A`: untracked scratch files lie around, and
  `git status` can list files that differ only in line endings. The real changes are
  in `git diff --ignore-cr-at-eol --numstat`.
- **If a build or test fails, loop and fix it before reporting done.** Report a
  failure you cannot fix; never report a pass you did not observe.
- **Don't add a compatibility feature flag** when you can just change the code.
  We trust internal call sites.
- **Don't comment WHAT the code does** — good identifiers do that. Comments are for
  WHY: hidden constraints, subtle invariants, workarounds for specific bugs.
- **Don't handle errors that can't happen.** Validate at system boundaries (user
  input, external APIs); trust internal code. But an error path must name the
  *true* cause — a handler that maps a broad exception to one narrated reason
  will eventually lie.

# 🔄 Compaction Rule

Keep the state of open PRs and CI, breaking changes, and what is still to do. This
file loads again afterwards, so its commands need no copy.

# 🗺️ Architecture Map

Entry points only: everything else can be read from the tree, and a copy here goes
stale.

- **Entry points** — `aurabackend/api_gateway/main.py` (FastAPI gateway, :8000,
  the only backend surface the frontend talks to); `aurabackend/uasr/service.py`
  (:8009, self-healing MAPE-K loop, separate container); `frontend/src/main.tsx`.
- **Core logic** — `aurabackend/api_gateway/routers/`, `aurabackend/uasr/`,
  `aurabackend/pipeline/`, `aurabackend/shared/`.
- **Non-obvious:** the counterfactual / financial-audit engine is NOT a separate
  service — it runs in-process inside the gateway.

# 🌿 Process (two-dev mode)

- **Branching** — default branch `main`. CI runs on every PR (once, any base) and
  on pushes to `main`; a branch with no PR gets no CI until its PR opens. Every
  change goes through a branch and a PR: the pre-push hook refuses a push to `main`.
  Dependent changes go up as **stacked PRs** (base = the PR below), merged bottom-up.
  Naming: `fix/bug-<n>-<slug>`, `feature/<slug>`, `docs/<slug>`.
- **A merge to `main` goes live** without another step, within about 20 minutes: CD
  publishes the images and the server's cron runs `deploy/aws-free-tier/redeploy.sh`
  every 15 minutes.
- **Tracking** — every bug gets an entry in `docs/BUG_REGISTRY.md` before its fix, then
  one branch and one PR. Sprint ids in older commits and docs (`S<N>`, `P-<N>`, `Sec-<N>`)
  are explained in `docs/SPRINTS.md`.
- **Commits** — Conventional Commits (`fix(frontend): …`, `feat(saas): …`). Body
  carries anchors cited, subsystems landed, non-obvious decisions, and verification.
  Co-author line names the model that actually wrote it.
- **All CI jobs green before merging.** Ruleset "Require CI on main" enforces the
  core jobs, so `gh pr merge --auto --merge` waits for green. Renaming or adding a
  required job means updating that ruleset, or every merge blocks. The job list
  lives in `.github/workflows/` — read it there, any copy here goes stale. **SDK Codegen
  Sync** fails when an `openapi.json` or `sdk_clients/` is out of date: after an API
  change run `scripts/regen_all_sdks.py` and commit the result.
- **Claude's memory is local, not shared.** If you learn something the other dev
  needs, write it into this file, a `.claude/rules/` file, or `docs/`.

# 📚 Pointers

`docs/BUG_REGISTRY.md` · `ARCHITECTURE.md` · `ENTERPRISE.md` · `STREAMING_FOUNDATIONS.md` ·
`docs/SPRINTS.md` (history up to September 2026).
Returning after a gap: `docs/HANDOFF_2026-11-27.md`. Its rules on DuckDB, secrets and
backups hold; its bug numbers and PR lists are from that day.

<!-- SPECKIT START -->
For additional context about technologies to be used, project structure,
shell commands, and other important information, read the current plan
<!-- SPECKIT END -->
