"""Out-of-process audit execution. The GIL-bound dowhy/econml fan-out runs here,
in a child process, so the gateway's event loop stays responsive.

``run_audit_subprocess`` is a top-level, picklable function (Windows spawn-safe)
and is ALSO directly callable in tests without the pool."""
from __future__ import annotations

import asyncio
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor
from typing import Any, Dict, Optional

_POOL: Optional[ProcessPoolExecutor] = None


def _leave_the_log_file_to_the_gateway() -> None:
    """Two processes that rotate one file lose each other's lines (BUG-594). This runs before the new
    process imports ``shared``, which opens the file; empty, because a .env file may name it too."""
    os.environ["LOG_FILE"] = ""


def get_audit_pool() -> Optional[ProcessPoolExecutor]:
    """Lazily create the process pool. Tests monkeypatch this to return None so
    the endpoint falls back to the default thread executor (no spawn flakiness).

    BUG-733: each process starts from nothing. A copy of the running gateway (Linux's default) has its
    locks as they were at that moment, its open connections and its objects, but none of its threads.
    Whatever waited for one of those threads waited until the next restart, and so did every later audit."""
    global _POOL
    if _POOL is None:
        _POOL = ProcessPoolExecutor(
            max_workers=int(os.getenv("AUDIT_POOL_WORKERS", "2")),
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_leave_the_log_file_to_the_gateway,
        )
    return _POOL


def discard_audit_pool(pool: Optional[ProcessPoolExecutor]) -> None:
    """Drop ``pool`` so the next audit gets a fresh one.

    BUG-298: a ProcessPoolExecutor whose child died (OOM-killed mid-audit on the small
    box) is permanently broken -- every later submit raises BrokenProcessPool -- and
    the pool was cached for the life of the process, so one dead child failed every
    tenant's audits until a restart. Only the pool that actually broke is dropped: a
    concurrent failure may already have replaced it.
    """
    global _POOL
    if pool is not None and _POOL is pool:
        _POOL = None
        pool.shutdown(wait=False, cancel_futures=True)


def run_demo_subprocess(scenario_id: str) -> Dict[str, Any]:
    """One of the shipped example audits, signed. It has no tenant: the data is the same
    for everyone, and so is the result."""
    from .demo_scenarios import get_scenario
    from .engine import run_job
    from .main import _DEMO_METHODS
    from .renderers import render

    scenario = get_scenario(scenario_id)
    query = scenario.query()
    artifact = asyncio.run(run_job(query, df=scenario.build_dataset(), methods=_DEMO_METHODS,
                                   critic_timeout=_critic_timeout()))
    artifact.rendered = render(artifact, query.audience)
    return artifact.model_dump(mode="json")


def run_query_subprocess(payload: Dict[str, Any]) -> Dict[str, Any]:
    """A query that somebody wrote themselves, on data that the caller has already read."""
    from .engine import run_job
    from .renderers import render

    query = payload["query"]
    artifact = asyncio.run(run_job(query, df=payload["df"], critic_timeout=_critic_timeout(),
                                   tenant=payload["tenant"]))
    artifact.rendered = render(artifact, query.audience)
    return artifact.model_dump(mode="json")


def _critic_timeout() -> float:
    """Bound the LLM adversarial critic so a numeric audit never blocks on a
    slow/rate-limited provider (the COMPAS run hung here). Deterministic
    checks still run; the skip is surfaced in the artifact warnings."""
    return float(os.getenv("AURA_AUDIT_CRITIC_TIMEOUT_S", "8"))


def run_audit_subprocess(payload: Dict[str, Any]) -> Dict[str, Any]:
    """resolve → clean → build query → run_job → attach honesty layer. Returns the
    signed artifact dict plus identification / sensitivity_headline / data_quality."""
    from .audit_mapping import (
        build_query_from_mapping,
        identification_statement,
        select_methods,
        sensitivity_headline,
        validate_and_prepare,
    )
    from .engine import run_job
    from .main import _resolve_dataset
    from .renderers import render

    df = asyncio.run(_resolve_dataset(f"uploaded_file:{payload['uploaded_file']}", payload.get("tenant_id")))
    # `eff` carries the auto-encoded column names (one-hot dummies, etc.) so the
    # DAG + identification statement adjust on the columns actually used.
    clean_df, dq, eff = validate_and_prepare(df, payload)
    query = build_query_from_mapping(clean_df, eff)
    methods = select_methods(eff.get("instrument"))

    # BUG-096: the tenant is part of the critic-cache key (engine._request_hash). It was
    # dropped here, so this path always hashed as tenant=None and two tenants auditing
    # structurally identical data could be served each other's cached critique.
    artifact = asyncio.run(run_job(query, df=clean_df, methods=methods,
                                   critic_timeout=_critic_timeout(),
                                   tenant=payload.get("tenant_id") or None))
    artifact.rendered = render(artifact, query.audience)

    result = artifact.model_dump(mode="json")
    result["identification"] = identification_statement(eff)
    result["sensitivity_headline"] = sensitivity_headline(result)
    result["data_quality"] = dq.model_dump()
    return result
