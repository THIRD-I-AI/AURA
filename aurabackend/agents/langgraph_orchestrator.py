"""
LangGraph DAG Orchestrator
==========================
Wraps the existing AURA specialists (Planner, SQLGenerator, Execution,
Visualization) in a LangGraph ``StateGraph`` with Pydantic-validated state
transitions.

Why this exists alongside ``agents/executor.py``:
  * ``DAGExecutor`` runs an arbitrary planner-emitted DAG with concurrency.
  * This orchestrator runs a fixed, well-known critical-path DAG
    (plan → sql → execute → visualize) with strict per-node contracts and
    deterministic state transitions — the path most chat queries take.

Both can coexist; the chat router can route to either depending on whether
the planner emits a chain that exceeds the canonical 4-stage path.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any, Dict, Literal, Optional

from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from agents.base import AgentContext, AgentResult, AgentStatus, BaseAgent
from agents.dpc_verifier import (
    dpc_enabled,
    dpc_max_rows,
    dpc_timeout,
    verify_sql_result,
)
from agents.planner import PlannerAgent
from agents.schemas import (
    AnalysisOutput,
    ChartSpec,
    ExecutionOutput,
    NodeError,
    OrchestratorState,
    PlannerOutput,
    PlanTask,
    SQLGenOutput,
    VerificationOutput,
    VisualizationOutput,
)
from agents.specialists.analysis_agent import AnalysisAgent
from agents.specialists.execution_agent import ExecutionAgent
from agents.specialists.sql_generator_agent import SQLGeneratorAgent
from agents.specialists.visualization_agent import VisualizationAgent
from shared.sql_expression_guard import reject_logging_sql

logger = logging.getLogger("aura.agents.langgraph")


# Construct a fresh specialist per orchestration step. Caching here would
# trap the *first* test's monkeypatched ``get_llm`` inside ``self.llm`` and
# leak it across tests; ``get_llm()`` already memoises at the provider layer
# so per-call instantiation is just a few dict lookups.

def _agent(cls: type) -> BaseAgent:
    return cls()


# ── Helpers ───────────────────────────────────────────────────────────

def _ctx_for(
    state: OrchestratorState,
    *,
    task_description: str,
    upstream: Optional[Dict[str, Any]] = None,
    extra_metadata: Optional[Dict[str, Any]] = None,
) -> AgentContext:
    return AgentContext(
        user_prompt=state.user_prompt,
        task_description=task_description,
        session_id=state.session_id,
        upstream_results=upstream or {},
        schema_context=dict(state.schema_context),
        connection=dict(state.connection),
        files=list(state.files),
        metadata={**state.metadata, **(extra_metadata or {})},
    )


def _err(state: OrchestratorState, node: str, msg: str, dur_ms: float) -> Dict[str, Any]:
    return {"errors": state.errors + [NodeError(node=node, message=msg, duration_ms=dur_ms)]}


def _completed(state: OrchestratorState, node: str) -> list[str]:
    return state.completed_nodes + [node]


# ── Nodes ─────────────────────────────────────────────────────────────

async def planner_node(state: OrchestratorState) -> Dict[str, Any]:
    t0 = time.perf_counter()
    res = await _agent(PlannerAgent).execute(
        _ctx_for(state, task_description=state.user_prompt)
    )
    dur = (time.perf_counter() - t0) * 1000

    if res.status == AgentStatus.FAILED:
        return _err(state, "planner", res.error or "planner failed", dur)

    try:
        plan = PlannerOutput(
            plan_id=res.output.get("plan_id", state.session_id),
            summary=res.output.get("summary", ""),
            estimated_duration_sec=int(res.output.get("estimated_duration_sec", 0) or 0),
            tasks=[PlanTask(**t) for t in res.output.get("tasks", [])],
        )
    except ValidationError as exc:
        return _err(state, "planner", f"plan schema invalid: {exc.errors()}", dur)

    return {"plan": plan, "completed_nodes": _completed(state, "planner")}


async def _write_sql(state: OrchestratorState, note: str = "") -> SQLGenOutput | str:
    """The model's query for this question, or the reason there is none."""
    sql_task = next(
        (t for t in (state.plan.tasks if state.plan else []) if t.agent_name == "SQLGeneratorAgent"),
        None,
    )
    description = sql_task.description if sql_task else state.user_prompt

    res = await _agent(SQLGeneratorAgent).execute(
        _ctx_for(state, task_description=description + note)
    )
    if res.status == AgentStatus.FAILED:
        return res.error or "sql gen failed"

    sql_text = (res.output.get("sql") or "").strip()
    if not sql_text:
        return "empty SQL output from generator"

    try:
        return SQLGenOutput(
            sql=sql_text,
            explanation=res.output.get("explanation"),
            dialect=res.output.get("dialect", "duckdb"),
        )
    except ValidationError as exc:
        return f"sql schema invalid: {exc.errors()}"


async def sql_gen_node(state: OrchestratorState) -> Dict[str, Any]:
    t0 = time.perf_counter()
    sql = await _write_sql(state)
    if isinstance(sql, str):
        return _err(state, "sql_gen", sql, (time.perf_counter() - t0) * 1000)
    return {"sql": sql, "completed_nodes": _completed(state, "sql_gen")}


async def _run_sql(state: OrchestratorState, sql: str) -> AgentResult:
    # ExecutionAgent reads SQL out of upstream_results — it accepts either a
    # raw string or a {"sql": ...} dict. Pass the dict shape so the agent's
    # markdown-fence stripping does not fire on already-clean SQL.
    return await _agent(ExecutionAgent).execute(
        _ctx_for(state, task_description="Execute generated SQL", upstream={"sql_gen": {"sql": sql}})
    )


async def execution_node(state: OrchestratorState) -> Dict[str, Any]:
    t0 = time.perf_counter()
    if state.sql is None:
        return _err(state, "execution", "no SQL to execute", 0.0)

    sql = state.sql
    res = await _run_sql(state, sql.sql)
    # BUG-647: the model writes its query without running it. When DuckDB refuses it, the
    # model gets DuckDB's reason and one more try; the user used to get the refusal.
    refusal = (res.output or {}).get("refusal") if res.status == AgentStatus.FAILED else None
    if refusal:
        again = await _write_sql(
            state, f"\n\nYour last query failed. Correct it.\nQUERY: {sql.sql}\nDUCKDB SAID: {refusal}")
        if isinstance(again, SQLGenOutput) and again.sql != sql.sql:
            sql = again
            res = await _run_sql(state, sql.sql)
    dur = (time.perf_counter() - t0) * 1000

    if res.status == AgentStatus.FAILED:
        # With the query the error is about: after a second try, not the first one.
        return {"sql": sql, **_err(state, "execution", res.error or "execution failed", dur)}

    try:
        records = list(res.output.get("records", []))
        out = ExecutionOutput(
            columns=list(res.output.get("columns", [])),
            records=records,
            rows=list(res.output.get("rows", [])),
            row_count=len(records),
            truncated=bool(res.output.get("truncated", False)),
        )
    except ValidationError as exc:
        return _err(state, "execution", f"execution schema invalid: {exc.errors()}", dur)

    return {"sql": sql, "execution": out, "completed_nodes": _completed(state, "execution")}


def _dpc_chat_enabled() -> bool:
    """Whether to cross-check on the INLINE chat path. Defaults to ON.

    Separate from ``AURA_DPC_ENABLED`` (which also defaults on) because that
    flag was written for the DAGExecutor path, where DPC was additionally
    gated behind ``params["execute"]`` and therefore never actually ran.
    Wiring the verifier into the always-on chat DAG means every ordinary
    chat query now pays an extra LLM round-trip and up to
    ``AURA_DPC_TIMEOUT_S`` (default 10s) of added latency in exchange for an
    independent cross-check on the answer. DSR-012 (2026-09-12): the user
    chose default-safe (verify by default) over default-fast, given AURA's
    audit/compliance surface — an operator who wants the faster, unverified
    path can opt back out.

    Set AURA_DPC_CHAT_ENABLED=0 to turn it off. It also respects the global
    AURA_DPC_ENABLED kill switch, so setting that to 0 disables both paths.
    """
    import os

    if not dpc_enabled():
        return False
    return os.getenv("AURA_DPC_CHAT_ENABLED", "1") == "1"


def _dpc_registry(con: Any) -> Any:
    """A ToolRegistry whose ``execute_sql`` runs against the SAME DuckDB
    connection the answer was produced from.

    Deliberately not ``agents.tools.register_all_tools``: that ``execute_sql``
    posts to the execution-sandbox service, which cannot see this request's
    in-process DuckDB tables. Cross-checking through it would compare the
    answer against *different data* and manufacture mismatches — worse than
    running no verification at all, because a false mismatch teaches users to
    ignore the warning.
    """

    from agents.tool_registry import Tool, ToolRegistry

    async def _exec(query: str, **_kwargs: Any) -> Dict[str, Any]:
        def _run() -> tuple[list[str], list[tuple]]:
            # BUG-598: the verifier's SQL is model-written too, and runs on the locked
            # connection the answer came from.
            reject_logging_sql(query)
            cur = con.execute(query)
            return [d[0] for d in cur.description], cur.fetchall()

        cols, rows = await asyncio.to_thread(_run)
        return {"columns": cols, "rows": [list(r) for r in rows]}

    reg = ToolRegistry()
    reg.register(Tool(
        name="execute_sql", fn=_exec, category="execution",
        description="Execute SQL against the request's DuckDB connection.",
    ))
    return reg


async def verify_node(state: OrchestratorState) -> Dict[str, Any]:
    """Cross-check the executed SQL against an independent pandas computation.

    Runs AFTER execution and reuses the rows it already produced, so a user's
    query is never executed twice. That is why DPC is not enabled through
    SQLGeneratorAgent's own ``execute`` path, which would re-run it.

    Never fails the request: verify_sql_result is internally bounded and
    returns ``skipped`` on any error, and a verification problem must not cost
    the user an answer that already computed successfully.
    """
    if not _dpc_chat_enabled() or state.sql is None or state.execution is None:
        return {}

    con = state.metadata.get("duckdb_con")
    if con is None:
        # No connection in scope — record honestly that the check did not run
        # rather than leaving a gap that reads as "verified".
        return {"verification": VerificationOutput(
            status="skipped", reason="no duckdb connection in scope")}

    try:
        # Late import, matching agents/base.py — shared.llm_provider imports
        # back into the agent layer, so a module-level import here would
        # reintroduce the cycle that comment warns about.
        from shared.llm_provider import get_llm

        vr = await verify_sql_result(
            state.user_prompt, state.sql.sql,
            state.execution.columns, state.execution.rows,
            _dpc_registry(con), await asyncio.to_thread(get_llm),
            timeout=dpc_timeout(), max_rows=dpc_max_rows(),
        )
        out = VerificationOutput(
            status=vr.status, verified=vr.verified, reason=vr.reason,
            pandas_expr=vr.pandas_expr, method=vr.method,
        )
    except Exception as exc:  # noqa: BLE001 — see docstring: never fail the request
        logger.warning("DPC verification errored (non-fatal): %s", exc)
        out = VerificationOutput(
            status="skipped", reason=f"verifier error: {type(exc).__name__}")

    if out.status == "mismatch":
        logger.warning("DPC mismatch for session %s: %s", state.session_id, out.reason)
    return {"verification": out, "completed_nodes": _completed(state, "verification")}


async def visualization_node(state: OrchestratorState) -> Dict[str, Any]:
    t0 = time.perf_counter()
    if state.execution is None or state.execution.row_count == 0:
        viz = VisualizationOutput(skipped_reason="no rows to visualize")
        return {"visualization": viz, "completed_nodes": _completed(state, "visualization")}

    # BAVT pivot: if the live BATS tracker can't afford this node's
    # projected cost, skip rather than risk a hard context cutoff.
    from shared.bavt import can_afford
    if can_afford("viz_run") is False:
        viz = VisualizationOutput(skipped_reason="BAVT pivot: insufficient token budget")
        return {"visualization": viz, "completed_nodes": _completed(state, "visualization")}

    res = await _agent(VisualizationAgent).execute(
        _ctx_for(
            state,
            task_description=state.user_prompt,
            upstream={"execution": {
                "records": state.execution.records,
                "columns": state.execution.columns,
                "rows": state.execution.rows,
            }},
        )
    )
    dur = (time.perf_counter() - t0) * 1000

    if res.status == AgentStatus.FAILED:
        return _err(state, "visualization", res.error or "visualization failed", dur)

    # BUG-433: VisualizationAgent writes its spec under "chart_spec". Only "chart" and
    # "chartSpec" were read, so the wrapper dict itself was taken as the spec and
    # every chart collapsed to an empty table.
    chart_payload = (
        res.output.get("chart_spec") or res.output.get("chart") or res.output.get("chartSpec") or res.output
    )
    if not isinstance(chart_payload, dict):
        return _err(state, "visualization", "viz output is not a dict", dur)

    try:
        chart = ChartSpec(
            type=chart_payload.get("type", "table"),
            x=chart_payload.get("x"),
            y=list(chart_payload.get("y") or []),
            title=chart_payload.get("title", ""),
            reason=chart_payload.get("reason", ""),
        )
    except ValidationError as exc:
        return _err(state, "visualization", f"chart schema invalid: {exc.errors()}", dur)

    viz = VisualizationOutput(chart=chart)
    return {"visualization": viz, "completed_nodes": _completed(state, "visualization")}


async def analysis_node(state: OrchestratorState) -> Dict[str, Any]:
    """Synthesise a narrative answer from rows + SQL + chart. Skipped on empty results."""
    t0 = time.perf_counter()
    if state.execution is None or state.execution.row_count == 0:
        out = AnalysisOutput(skipped_reason="no rows to analyse")
        return {"analysis": out, "completed_nodes": _completed(state, "analysis")}

    # BAVT pivot: drop the narrative synthesis step when the budget is
    # too tight — the user still has SQL + raw rows + chart from
    # upstream nodes, and surfacing a structured "skipped" beats a
    # crashed run from a context-window blow-up.
    from shared.bavt import can_afford
    if can_afford("analysis_run") is False:
        out = AnalysisOutput(skipped_reason="BAVT pivot: insufficient token budget")
        return {"analysis": out, "completed_nodes": _completed(state, "analysis")}

    # AnalysisAgent reads ``records / columns / sql / chart_spec`` out of
    # upstream_results — assemble the same shape from typed state.
    chart_dict: Optional[Dict[str, Any]] = None
    if state.visualization and state.visualization.chart:
        chart_dict = state.visualization.chart.model_dump()

    upstream: Dict[str, Any] = {
        "execution": {
            "records": state.execution.records,
            "columns": state.execution.columns,
        },
        "sql_gen": {"sql": state.sql.sql if state.sql else None},
    }
    if chart_dict is not None:
        upstream["visualization"] = {"chart_spec": chart_dict}

    res = await _agent(AnalysisAgent).execute(
        _ctx_for(state, task_description=state.user_prompt, upstream=upstream)
    )
    dur = (time.perf_counter() - t0) * 1000

    if res.status == AgentStatus.FAILED:
        return _err(state, "analysis", res.error or "analysis failed", dur)

    try:
        out = AnalysisOutput(
            conclusion=res.output.get("conclusion"),
            stats=dict(res.output.get("stats") or {}),
        )
    except ValidationError as exc:
        return _err(state, "analysis", f"analysis schema invalid: {exc.errors()}", dur)

    return {"analysis": out, "completed_nodes": _completed(state, "analysis")}


# ── Routing ───────────────────────────────────────────────────────────

def _last_error_node(state: OrchestratorState) -> Optional[str]:
    return state.errors[-1].node if state.errors else None


# NOTE on node naming: LangGraph rejects node IDs that collide with state
# field names (because reducers use the same key namespace). Our state has
# ``plan``, ``sql``, ``execution``, ``visualization``, ``analysis`` slots,
# so node IDs use the *_run suffix instead.

def _route_after_planner(state: OrchestratorState) -> Literal["sql_run", "end"]:
    if _last_error_node(state) == "planner":
        return "end"
    if state.plan and state.plan.has_sql_path:
        return "sql_run"
    return "end"


def _route_after_sql_gen(state: OrchestratorState) -> Literal["exec_run", "end"]:
    if _last_error_node(state) == "sql_gen" or state.sql is None:
        return "end"
    return "exec_run"


def _route_after_execution(state: OrchestratorState) -> Literal["viz_run", "end"]:
    if _last_error_node(state) == "execution" or state.execution is None:
        return "end"
    return "viz_run"


def _route_after_visualization(state: OrchestratorState) -> Literal["analysis_run", "end"]:
    # Visualization failure shouldn't cancel analysis — a missing chart
    # still leaves rows worth narrating. Only skip analysis when the
    # chat caller explicitly opted out.
    if state.metadata.get("skip_analysis"):
        return "end"
    return "analysis_run"


def _entry_point(state: OrchestratorState) -> Literal["planner", "sql_run"]:
    """Conditional START router: chat passes ``skip_planner=True`` because
    it has already decided the canonical NL→SQL→Execute→Viz→Analyse path."""
    if state.metadata.get("skip_planner"):
        return "sql_run"
    return "planner"


# ── Graph builder ─────────────────────────────────────────────────────

def build_graph():
    g = StateGraph(OrchestratorState)
    g.add_node("planner", planner_node)
    g.add_node("sql_run", sql_gen_node)
    g.add_node("exec_run", execution_node)
    g.add_node("verify_run", verify_node)
    g.add_node("viz_run", visualization_node)
    g.add_node("analysis_run", analysis_node)

    # Conditional entry — Planner-led runs vs. chat's explicit-plan path.
    g.add_conditional_edges(
        START, _entry_point,
        {"planner": "planner", "sql_run": "sql_run"},
    )
    g.add_conditional_edges(
        "planner", _route_after_planner,
        {"sql_run": "sql_run", "end": END},
    )
    g.add_conditional_edges(
        "sql_run", _route_after_sql_gen,
        {"exec_run": "exec_run", "end": END},
    )
    # The successful branch of _route_after_execution now passes through DPC
    # verification first. Its contract is unchanged (it still returns
    # "viz_run"/"end") — only the destination behind that key moved, so the
    # routing logic did not have to learn about verification.
    g.add_conditional_edges(
        "exec_run", _route_after_execution,
        {"viz_run": "verify_run", "end": END},
    )
    # Unconditional: verification annotates the answer and must never divert
    # or drop a result that already computed successfully.
    g.add_edge("verify_run", "viz_run")
    g.add_conditional_edges(
        "viz_run", _route_after_visualization,
        {"analysis_run": "analysis_run", "end": END},
    )
    g.add_edge("analysis_run", END)

    return g.compile()


_GRAPH = None


def get_graph():
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = build_graph()
    return _GRAPH


async def run_orchestrator(
    user_prompt: str,
    *,
    session_id: Optional[str] = None,
    files: Optional[list[str]] = None,
    connection: Optional[Dict[str, Any]] = None,
    schema_context: Optional[Dict[str, Any]] = None,
    metadata: Optional[Dict[str, Any]] = None,
    token_budget: Optional[int] = None,
    tool_call_budget: Optional[int] = None,
    wall_seconds: Optional[float] = None,
    skip_planner: bool = False,
    skip_analysis: bool = False,
    duckdb_con: Any = None,
) -> OrchestratorState:
    """One-shot driver. Returns the final validated ``OrchestratorState``.

    When any of ``token_budget`` / ``tool_call_budget`` / ``wall_seconds`` is
    supplied, BATS is enabled for this run: a ``BudgetTracker`` is bound to
    the current async context, every LLM call debits tokens automatically,
    every node debits one tool-call, and a depleted budget fails the next
    agent — which the conditional edges route straight to END.
    """
    sid = session_id or uuid.uuid4().hex[:12]
    merged_metadata: Dict[str, Any] = {**(metadata or {})}
    # Routing flags + the DuckDB connection ride on metadata so they
    # flow into every node's AgentContext via _ctx_for without expanding
    # the OrchestratorState surface area for every new option.
    if skip_planner:
        merged_metadata["skip_planner"] = True
    if skip_analysis:
        merged_metadata["skip_analysis"] = True
    if duckdb_con is not None:
        merged_metadata["duckdb_con"] = duckdb_con

    initial = OrchestratorState(
        user_prompt=user_prompt,
        session_id=sid,
        files=files or [],
        connection=connection or {},
        schema_context=schema_context or {},
        metadata=merged_metadata,
    )

    bats_enabled = any(v is not None for v in (token_budget, tool_call_budget, wall_seconds))
    token = None
    if bats_enabled:
        from shared.budget import BudgetTracker, set_current_budget
        tracker_kwargs: Dict[str, Any] = {"session_id": sid}
        if token_budget is not None:
            tracker_kwargs["token_budget"] = token_budget
        if tool_call_budget is not None:
            tracker_kwargs["tool_call_budget"] = tool_call_budget
        if wall_seconds is not None:
            tracker_kwargs["wall_seconds"] = wall_seconds
        token = set_current_budget(BudgetTracker(**tracker_kwargs))

    try:
        final = await get_graph().ainvoke(initial)
    finally:
        if token is not None:
            from shared.budget import reset_current_budget
            reset_current_budget(token)

    # ainvoke returns a state dict (or the model, depending on langgraph
    # version) — re-validate so callers always get a typed instance.
    return OrchestratorState.model_validate(final)
