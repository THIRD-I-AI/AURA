"""
AURA MCP Server — DuckDB Analytics + Distributed Metadata
==========================================================
Exposes two physical data stores to MCP clients (Claude Code, AURA agents):

  * **DuckDB** (local analytics warehouse, the file written by the UASR
    MAPE-K worker and the chat upload pipeline).
  * **Distributed metadata layer** (Postgres-wire: CockroachDB or YugabyteDB
    in production; SQLite in dev). Holds ``data_sources``, ``documents``,
    user/connection/saved-query rows.

Why MCP instead of stuffing schema into every prompt: agents call
``metadata.search_columns`` or ``duckdb.describe_table`` *on demand* and only
pull the slice they need — keeping the chat prompt under
``AURA_MAX_TOKENS_PER_REQUEST`` even with 70+ column schemas.

Security
--------
* Read-only: ``duckdb.query`` is parsed with ``sqlglot`` and rejects
  anything that isn't a single ``SELECT`` (or ``WITH … SELECT``). DDL/DML
  fail closed.
* Metadata access goes through SQLAlchemy reflection or
  parameterised statements — never string-concatenated SQL.
* HTTP transport (SSE) requires ``AURA_MCP_API_KEY`` to be set and gates
  every request on ``Authorization: Bearer <AURA_MCP_API_KEY>``. Stdio
  transport inherits the parent process's identity (Claude Code session).
* Row caps: ``query`` and ``sample_table`` clamp to a
  ``AURA_MCP_MAX_ROWS`` limit (default 200).

Wire it into Claude Code
------------------------
    claude mcp add aura-analytics -- python -m mcp_servers.aura_mcp_server
"""
from __future__ import annotations

import argparse
import hmac
import inspect
import json
import logging
import os
from typing import Any, Dict, List, Optional

from shared.sql_identifiers import quote_identifier

logger = logging.getLogger("aura.mcp.server")

# ── Optional deps — fail loudly only when actually invoked ────────────

try:
    from mcp.server.fastmcp import FastMCP  # mcp <2.0
    _MCP_AVAILABLE = True
except ImportError:
    try:
        from mcp.server import MCPServer as FastMCP  # mcp >=2.0: FastMCP renamed to MCPServer
        _MCP_AVAILABLE = True
    except ImportError:  # pragma: no cover
        FastMCP = None  # type: ignore[assignment]
        _MCP_AVAILABLE = False
        try:
            # Is mcp installed at all, just under a moved API? Ask the
            # DISTRIBUTION, not the module: `mcp` exposes no __version__, so
            # reading the attribute would report "unknown" and drop the one
            # detail that makes this message actionable.
            from importlib.metadata import version as _dist_version
            _MCP_IMPORT_ERROR = (
                f"mcp {_dist_version('mcp')} is installed, but no FastMCP server class was "
                "found at mcp.server.fastmcp.FastMCP (mcp<2.0) or mcp.server.MCPServer "
                "(mcp>=2.0). Its API may have moved again."
            )
        except Exception:
            _MCP_IMPORT_ERROR = "mcp package not installed. Run: pip install 'mcp[cli]>=2.0'"

try:
    import sqlglot
    from sqlglot import exp as _sqlglot_exp
    _SQLGLOT_AVAILABLE = True
except ImportError:  # pragma: no cover
    sqlglot = None  # type: ignore[assignment]
    _sqlglot_exp = None  # type: ignore[assignment]
    _SQLGLOT_AVAILABLE = False


# ── Config ────────────────────────────────────────────────────────────

DUCKDB_PATH = os.getenv("AURA_MCP_DUCKDB_PATH", os.getenv("UASR_DUCKDB_PATH", "data/uasr_lake.duckdb"))
METADATA_DSN = os.getenv(
    "AURA_MCP_METADATA_DSN",
    # Defaults to the existing metadata SQLite. In prod set this to:
    #   postgresql+asyncpg://user:pw@cockroach-host:26257/aura?sslmode=verify-full
    # (CockroachDB) or postgresql+asyncpg://user:pw@yb-host:5433/aura
    # (YugabyteDB YSQL).
    os.getenv("METADATA_DATABASE_URL", "sqlite+aiosqlite:///data/metadata.db"),
)
MAX_ROWS = int(os.getenv("AURA_MCP_MAX_ROWS", "200"))

# BUG-422: the counterfactual handlers take their caller from FastAPI's
# Depends(require_user). Called in-process without `user`, they received the Depends
# object itself: submit raised AttributeError and get could never match a tenant. The
# MCP server has one credential and no per-user identity, so its jobs are stamped
# with, and read back under, this one principal.
_MCP_PRINCIPAL: Dict[str, Any] = {"sub": "aura-mcp"}


# ── Connection caches ─────────────────────────────────────────────────

_duck_con: Any = None
_meta_engine: Any = None


def _get_duckdb():
    """Read-only DuckDB handle. Reused across tool calls."""
    global _duck_con
    if _duck_con is None:
        import duckdb
        # ``read_only=True`` lets multiple processes (this server + the
        # UASR worker) share the same .duckdb file safely.
        _duck_con = duckdb.connect(DUCKDB_PATH, read_only=True)
        # BUG-196: duckdb_query runs caller SQL here; the file is already open, so no
        # further filesystem/network access is needed.
        _duck_con.execute("SET enable_external_access=false")
        _duck_con.execute("SET lock_configuration=true")
    return _duck_con


async def _get_meta_engine():
    global _meta_engine
    if _meta_engine is None:
        from sqlalchemy.ext.asyncio import create_async_engine

        from shared.sqlite_connection import connect_args
        _meta_engine = create_async_engine(
            METADATA_DSN, future=True, pool_pre_ping=True, connect_args=connect_args(METADATA_DSN))
    return _meta_engine


# ── SQL safety ────────────────────────────────────────────────────────

def _assert_select_only(sql: str) -> str:
    """Raise ValueError unless ``sql`` is a single SELECT (CTEs and set operations
    allowed); return the SQL to execute."""
    if not _SQLGLOT_AVAILABLE:
        # Conservative fallback: only the "select" / "with" prefixes pass.
        head = sql.lstrip().split(None, 1)[0].lower() if sql.strip() else ""
        if head not in {"select", "with"}:
            raise ValueError("Only SELECT statements are permitted (sqlglot unavailable)")
        return sql.strip().rstrip(";")

    statements = sqlglot.parse(sql, read="duckdb")
    if len(statements) != 1:
        raise ValueError("Exactly one statement allowed")
    stmt = statements[0]
    # BUG-521: UNION/EXCEPT/INTERSECT are read-only and were wrongly refused.
    allowed = (_sqlglot_exp.Select, _sqlglot_exp.Subquery, _sqlglot_exp.With, _sqlglot_exp.SetOperation)
    if stmt is None or not isinstance(stmt, allowed):
        raise ValueError(f"Statement type {type(stmt).__name__} not allowed; SELECT only")
    # Defensive: walk the tree for any DML/DDL nodes.
    forbidden = (
        _sqlglot_exp.Insert, _sqlglot_exp.Update, _sqlglot_exp.Delete,
        _sqlglot_exp.Drop, _sqlglot_exp.Alter, _sqlglot_exp.Create,
        _sqlglot_exp.TruncateTable, _sqlglot_exp.Merge,
    )
    for node in stmt.walk():
        if isinstance(node, forbidden):
            raise ValueError(f"Disallowed clause: {type(node).__name__}")
    # BUG-521: regenerate from the validated AST so a trailing ';' or '--' comment
    # cannot land inside the row-cap wrapper's parentheses and break it.
    return stmt.sql(dialect="duckdb")


# ── Server build ──────────────────────────────────────────────────────

def _ctor_takes_host() -> bool:
    # mcp<2 reads host/port in the constructor; mcp>=2 dropped them there and takes
    # the host per app (sse_app(host=...)), where it also picks the rebinding guard.
    return FastMCP is not None and "host" in inspect.signature(FastMCP.__init__).parameters


def build_server(host: str = "127.0.0.1", port: int = 8000) -> "FastMCP":
    if not _MCP_AVAILABLE:
        raise RuntimeError(_MCP_IMPORT_ERROR)

    # BUG-520: on mcp<2 host/port reach Settings only through the constructor (env
    # vars set later never do), and the localhost-only DNS-rebinding guard is chosen
    # from the host given here.
    listen = {"host": host, "port": port} if _ctor_takes_host() else {}
    server = FastMCP(
        **listen,
        name="aura-analytics",
        instructions=(
            "AURA analytics + metadata. Prefer `metadata.search_columns` "
            "before reading whole-table schemas — it returns just the columns "
            "matching a keyword across every registered source."
        ),
    )

    # ── DuckDB tools ──────────────────────────────────────────────────

    @server.tool(description="List all tables in the local DuckDB analytics warehouse.")
    def duckdb_list_tables() -> List[str]:
        con = _get_duckdb()
        rows = con.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'main' ORDER BY table_name"
        ).fetchall()
        return [r[0] for r in rows]

    @server.tool(
        description="Describe one DuckDB table: column name, type, nullable. "
                    "Always prefer this over reading raw CSV headers."
    )
    def duckdb_describe_table(table: str) -> List[Dict[str, Any]]:
        con = _get_duckdb()
        rows = con.execute(
            "SELECT column_name, data_type, is_nullable "
            "FROM information_schema.columns "
            "WHERE table_schema = 'main' AND table_name = ? "
            "ORDER BY ordinal_position",
            [table],
        ).fetchall()
        return [
            {"column": r[0], "type": r[1], "nullable": r[2] == "YES"}
            for r in rows
        ]

    @server.tool(description="Return up to N sample rows from a DuckDB table (default 5, max enforced).")
    def duckdb_sample_table(table: str, n: int = 5) -> Dict[str, Any]:
        con = _get_duckdb()
        n = max(1, min(n, MAX_ROWS))
        # Quoted identifier — safe because the table name comes through as a
        # parameter is not supported in the FROM clause; we whitelist via
        # information_schema first.
        existing = con.execute(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema='main' AND table_name=?",
            [table],
        ).fetchone()
        if not existing:
            raise ValueError(f"Unknown table: {table}")
        cur = con.execute(f'SELECT * FROM {quote_identifier(table)} LIMIT ?', [n])
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
        return {
            "columns": cols,
            "rows": [list(r) for r in rows],
            "row_count": len(rows),
        }

    @server.tool(
        description="Run a read-only SELECT against DuckDB. Rejected if not a "
                    "single SELECT/CTE (parsed by sqlglot). Hard row cap applies."
    )
    def duckdb_query(sql: str, limit: int = 50) -> Dict[str, Any]:
        sql = _assert_select_only(sql)
        limit = max(1, min(limit, MAX_ROWS))
        con = _get_duckdb()
        # Wrap the user query so we cap rows even if they forgot LIMIT,
        # without rewriting their AST.
        wrapped = f"SELECT * FROM ({sql}) AS _aura_q LIMIT {limit}"
        cur = con.execute(wrapped)
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
        return {
            "columns": cols,
            "rows": [list(r) for r in rows],
            "row_count": len(rows),
            "truncated": len(rows) >= limit,
        }

    # ── Metadata tools (CockroachDB / YugabyteDB / Postgres) ──────────

    @server.tool(description="List registered data sources from the distributed metadata layer.")
    async def metadata_list_sources() -> List[Dict[str, Any]]:
        from sqlalchemy import text
        engine = await _get_meta_engine()
        async with engine.connect() as con:
            res = await con.execute(text(
                "SELECT id, name, type, connection_id, created_at "
                "FROM data_sources ORDER BY created_at DESC LIMIT 500"
            ))
            return [dict(r._mapping) for r in res]

    @server.tool(
        description="Get the cached schema document for one data source by id. "
                    "Returns column lists, sample stats, and tags from the "
                    "metadata `documents` table — much smaller than re-introspecting."
    )
    async def metadata_get_schema(source_id: str) -> Optional[Dict[str, Any]]:
        from sqlalchemy import text
        engine = await _get_meta_engine()
        async with engine.connect() as con:
            res = await con.execute(
                text(
                    "SELECT id, title, body, tags, details "
                    "FROM documents WHERE source_type='schema' AND id=:sid LIMIT 1"
                ),
                {"sid": source_id},
            )
            row = res.first()
            if row is None:
                return None
            d = dict(row._mapping)
            # SQLite returns JSON columns as text; Postgres/CockroachDB
            # returns dicts. Normalise so the agent always sees structures.
            for k in ("tags", "details"):
                v = d.get(k)
                if isinstance(v, str):
                    try:
                        d[k] = json.loads(v)
                    except json.JSONDecodeError:
                        pass
            return d

    @server.tool(
        description="Search every registered source's schema for columns "
                    "matching a keyword (case-insensitive substring on the "
                    "column name). Returns one row per (source, table, "
                    "column) hit — exact name + dtype + nullability + a "
                    "small sample of values. Backed by the structured "
                    "schema_columns table populated at upload time."
    )
    async def metadata_search_columns(keyword: str, limit: int = 50) -> List[Dict[str, Any]]:
        from sqlalchemy import text
        if not keyword.strip():
            raise ValueError("keyword must not be empty")
        engine = await _get_meta_engine()
        # Match on column_name_lower for an indexable case-insensitive scan
        # — the prior LIKE-on-body forced a full-table seq scan over
        # multi-KB markdown blobs. With a structured index this is O(log N).
        pattern = f"%{keyword.strip().lower()}%"
        async with engine.connect() as con:
            res = await con.execute(
                text(
                    "SELECT source_id, table_name, column_name, data_type, "
                    "       is_nullable, ordinal_position, sample_values "
                    "FROM schema_columns "
                    "WHERE column_name_lower LIKE :pat "
                    "ORDER BY source_id, table_name, ordinal_position "
                    "LIMIT :lim"
                ),
                {"pat": pattern, "lim": min(limit, MAX_ROWS)},
            )
            rows = [dict(r._mapping) for r in res]
        # SQLite returns JSON columns as strings; Postgres/CockroachDB
        # returns parsed Python objects. Normalise so agents always see
        # a list. Same dialect-normalisation pattern as get_schema.
        for row in rows:
            v = row.get("sample_values")
            if isinstance(v, str):
                try:
                    row["sample_values"] = json.loads(v)
                except json.JSONDecodeError:
                    row["sample_values"] = []
        return rows

    @server.tool(
        description="Return every column for one (source, table) tuple "
                    "from the structured schema_columns table. Cheaper than "
                    "duckdb_describe_table when the agent already knows the "
                    "table is registered — no DuckDB connection needed."
    )
    async def metadata_describe_table(source_id: str, table_name: str) -> List[Dict[str, Any]]:
        from sqlalchemy import text
        engine = await _get_meta_engine()
        async with engine.connect() as con:
            res = await con.execute(
                text(
                    "SELECT column_name, data_type, is_nullable, "
                    "       ordinal_position, sample_values "
                    "FROM schema_columns "
                    "WHERE source_id=:sid AND table_name=:tn "
                    "ORDER BY ordinal_position"
                ),
                {"sid": source_id, "tn": table_name},
            )
            rows = [dict(r._mapping) for r in res]
        for row in rows:
            v = row.get("sample_values")
            if isinstance(v, str):
                try:
                    row["sample_values"] = json.loads(v)
                except json.JSONDecodeError:
                    row["sample_values"] = []
        return rows

    # ── Counterfactual Audit Engine ───────────────────────────────────

    @server.tool(
        description=(
            "Submit a counterfactual estimation job ('what would Y have "
            "been if X had been different?'). Returns {job_id}; poll "
            "counterfactual_get to retrieve the artifact when ready. The "
            "artifact includes 4 estimator runs, 4 refutation tests, an "
            "adversarial critic's challenges, a confidence label, and a "
            "TRAIGA hash-sealed audit reference."
        )
    )
    async def counterfactual_run(query: Dict[str, Any]) -> Dict[str, Any]:
        from counterfactual_service.main import submit_job
        from counterfactual_service.schemas import CounterfactualQuery
        return await submit_job(CounterfactualQuery(**query), user=_MCP_PRINCIPAL)

    @server.tool(
        description=(
            "Fetch the status (and full artifact, if ready) for a "
            "counterfactual job by job_id. State is one of: queued, "
            "running, succeeded, failed."
        )
    )
    async def counterfactual_get(job_id: str) -> Dict[str, Any]:
        from counterfactual_service.main import get_job
        return await get_job(job_id, user=_MCP_PRINCIPAL)

    # ── Resources (read-only context endpoints) ───────────────────────

    @server.resource("aura://duckdb/tables", description="DuckDB table catalogue (machine-readable).")
    def _tables_resource() -> str:
        return json.dumps(duckdb_list_tables())

    @server.resource("aura://config", description="MCP server configuration snapshot.")
    def _config_resource() -> str:
        return json.dumps({
            "duckdb_path": DUCKDB_PATH,
            "metadata_dsn_redacted": _redact_dsn(METADATA_DSN),
            "max_rows": MAX_ROWS,
        })

    return server


_SECRET_QUERY_MARKERS = ("pass", "pwd", "secret", "token", "key", "auth", "credential")


def _redact_dsn(dsn: str) -> str:
    """Strip credentials from a SQLAlchemy URL for safe logging/exposure."""
    try:
        from sqlalchemy.engine.url import make_url
        url = make_url(dsn)
        if url.password:
            url = url.set(password="***")
        # BUG-522: libpq/asyncpg DSNs can carry the password (or sslpassword, a token)
        # as a query parameter, which the rendered URL prints verbatim.
        if url.query:
            url = url.set(query={
                k: ("***" if any(m in k.lower() for m in _SECRET_QUERY_MARKERS) else v)
                for k, v in url.query.items()
            })
        return str(url)
    except Exception:
        return "<opaque>"


# ── Entry points ──────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(prog="aura-mcp-server")
    parser.add_argument(
        "--http", type=int, default=None,
        help="Run SSE transport on the given port (default: stdio).",
    )
    parser.add_argument("--log-level", default=os.getenv("AURA_MCP_LOG_LEVEL", "INFO"))
    args = parser.parse_args()

    logging.basicConfig(level=args.log_level)

    if args.http is None:
        # stdio — what Claude Code launches when added via `claude mcp add`
        build_server().run(transport="stdio")
    else:
        # SSE — for in-cluster agents calling over the network.
        # BUG-542: this transport exposes every tenant's sources and the whole lake,
        # so it fails closed without a key instead of serving anonymously.
        api_key = os.getenv("AURA_MCP_API_KEY", "")
        if not api_key:
            raise SystemExit("AURA_MCP_API_KEY must be set to run the HTTP (SSE) transport")
        import uvicorn
        host = os.getenv("FASTMCP_HOST", "0.0.0.0")
        uvicorn.run(
            _require_api_key(sse_app(build_server(host=host, port=args.http), host), api_key),
            host=host,
            port=args.http,
            log_level=args.log_level.lower(),
        )


def sse_app(server: "FastMCP", host: str) -> Any:
    """The SSE Starlette app, with the rebinding guard chosen for ``host`` on either mcp API."""
    return server.sse_app() if _ctor_takes_host() else server.sse_app(host=host)


def _require_api_key(app: Any, api_key: str) -> Any:
    expected = f"Bearer {api_key}".encode()

    async def gated(scope, receive, send):
        if scope["type"] == "http":
            supplied = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(supplied, expected):
                await send({
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [(b"content-type", b"text/plain"), (b"www-authenticate", b"Bearer")],
                })
                await send({"type": "http.response.body", "body": b"Unauthorized"})
                return
        await app(scope, receive, send)

    return gated


if __name__ == "__main__":
    main()
