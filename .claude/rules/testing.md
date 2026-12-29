---
description: Test requirements, the pre-push gate, and the optional-dependency tier pattern
paths:
  - "aurabackend/tests/**"
  - "aurabackend/tests_contract/**"
  - "**/test_*.py"
  - "frontend/src/**/*.test.ts"
  - "frontend/src/**/*.test.tsx"
  - "frontend/e2e/**"
---

# Testing Requirements

- New features ship with their tests in the same change. Write the code and its
  assertions together, not the code first.
- Assert edge cases explicitly: unauthenticated caller, null/absent input,
  timeout, and the tenant-isolation boundary where one exists.
- Run the tests before reporting success. A test you did not run is not evidence.

## Pre-push protocol

CI blocks on these, so run them before you push:

```sh
# Backend, from aurabackend/: the same ruff check as CI, over the whole tree
../.venv/Scripts/python.exe -m ruff check .
../.venv/Scripts/python.exe -m pytest tests/<the_file_you_touched>.py --tb=short

# Frontend, from frontend/, only if you touched it: the build is the typecheck
npm run build && npx eslint src --max-warnings 0 && npx vitest run
```

Each pytest process keeps its databases and signing keys in a folder of its own
(`tests/conftest.py`), so several can run at once, also beside a push. CI runs the
suite with `pytest-xdist`: `-n 4 --dist loadfile`.

## Tier A + Tier B, for optional dependencies

- **Tier A** — pure Python, no optional deps. Runs on the base backend lane always.
- **Tier B** — needs an optional dep (Postgres, dowhy, faiss). Gate with
  `pytest.mark.skipif(not <dep>_available())` or an `AURA_*_TEST_DSN` env var,
  and **add a dedicated CI lane that installs the dep and runs the file**.
  Never silently skip and hope the gate catches it — a skipped test reports green.

## Order dependence

A test that passes in the suite but fails alone is a defect, not a quirk: it is
consuming state some earlier test left behind. Make it create its own fixture
data. Verify both orderings before calling it fixed.

## Edge coverage & teardown

- High-failure edges get their own explicit test, not incidental coverage:
  timeouts, boundary/malformed inputs, and connection interruptions.
- Every pipeline/integration test that creates transient files or tables tears
  them down completely, even on failure (`finally:` / fixture teardown) — a
  leftover artifact is how order-dependence bugs get born (see above).
