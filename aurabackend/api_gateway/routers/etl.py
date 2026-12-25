"""
ETL Router
===========
ETL pipeline endpoints: preview source, execute transforms, natural language,
and file download.
"""

import asyncio
import decimal
import json
import math
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from pipeline.engine import (
    PipelineEngine,
    _client_error,
    quarantine_table_name,
    run_steps,
    tenant_output_dir,
    write_quarantine,
)
from pipeline.generator import STEP_TYPES_DOC
from pipeline.heal import HealUnavailable, RunHealer
from pipeline.models import ProcessingStep
from shared.error_handler import sanitize_error
from shared.logging_config import get_logger
from shared.storage import get_storage_backend
from shared.storage.base import safe_object_name, tenant_slug
from shared.streaming_manager import TOPIC_ETL, streaming_manager

from .workspaces import _request_tenant, current_workspace_id

logger = get_logger("aura.api_gateway.etl")

router = APIRouter(tags=["ETL"])


# ── Models ───────────────────────────────────────────────────────────

class ETLTransformStep(ProcessingStep):
    """A pipeline step. Its settings may also go by the names these endpoints used first ("mappings", "to_type", ...)."""


class ETLPipelineRequest(BaseModel):
    name: str = "Untitled Pipeline"
    source_file: str = Field(..., description="Uploaded filename to use as source")
    destination_format: str = Field(default="csv", description="Output format: csv, parquet, json")
    destination_filename: Optional[str] = None
    transforms: List[ETLTransformStep] = Field(default_factory=list)
    preview_only: bool = False


class ETLNaturalLanguageRequest(BaseModel):
    source_file: str
    instruction: str
    destination_format: str = "csv"


# ── Helpers ──────────────────────────────────────────────────────────

def _serialize_value(val: Any) -> Any:
    """Make DuckDB values JSON-serializable."""
    if val is None:
        return None
    if isinstance(val, decimal.Decimal):
        if val == int(val):
            return int(val)
        return float(val)
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            return None
        if val == int(val) and abs(val) < 2**53:
            return int(val)
        return round(val, 10)
    if isinstance(val, (datetime,)):
        return val.isoformat()
    if hasattr(val, 'isoformat'):
        return val.isoformat()
    return val


from shared.sql_identifiers import quote_identifier as _q  # noqa: E402
from shared.sql_identifiers import quote_literal  # noqa: E402


def etl_quarantine_id(table_name: str) -> str:
    """The id an /etl/execute run's quarantined rows are filed under (ADR-002 phase 2b).

    An ETL run has no saved pipeline, so its source file is its identity: every run
    of the same file heals against one baseline (``etl:<stem>:<stem>`` in UASR,
    scoped to the tenant) and holds rows aside in one table,
    ``_aura_quarantine_etl_<stem>``, in the tenant's own pipeline_tables.duckdb.
    """
    return f"etl_{table_name}"


# BUG-500: the source table is named after the file stem, which the stem
# sanitizer reduces to [A-Za-z0-9_]. A '-' keeps the pipeline's own table out of
# that namespace, so '_etl_output.csv' no longer collides with it.
_ETL_OUTPUT = "_etl-output"


def _copy_or_cleanup(con: Any, sql: str, output_path: str) -> None:
    """Run a COPY ... TO statement; if it fails part-way, delete the partial file (BUG-194)."""
    try:
        con.execute(sql)
    except Exception:
        try:
            os.remove(output_path)
        except OSError:
            pass
        raise


# ── Endpoints ────────────────────────────────────────────────────────

@router.post("/etl/preview-source")
async def etl_preview_source(payload: Dict[str, Any], request: Request):
    """Preview the schema + first N rows of a source file."""
    from shared.data_utils import smart_load_file
    from shared.duckdb_factory import new_connection

    source_file = payload.get("source_file", "")
    # BUG-188: limit came straight from the JSON body and was spliced into the SQL.
    try:
        limit = max(1, min(int(payload.get("limit", 20)), 1000))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="limit must be an integer")
    tenant = _request_tenant(request)
    backend = get_storage_backend()

    # Sec-2 #36 / S45: user-supplied source_file must be sandboxed under the
    # tenant's storage namespace, and read through the active StorageBackend
    # (not a hardcoded local path) so this works under both
    # AURA_STORAGE_BACKEND=local and =s3 (see BUG-035). This endpoint was
    # missed when its two siblings below (run-pipeline and natural-language)
    # were hardened for path traversal — safe_object_name() rejects the same
    # class of attack (absolute paths, "..", separators, NUL) that
    # safe_join() did, at the object-name layer the backend itself enforces.
    try:
        safe_name = safe_object_name(source_file)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid source filename")
    if not await asyncio.to_thread(backend.exists, tenant, safe_name):
        raise HTTPException(status_code=404, detail=f"Source file '{source_file}' not found in uploads")
    duckdb_uri = backend.duckdb_uri(tenant, safe_name)

    con = None
    try:
        con = new_connection()
        table_name = re.sub(r"[^A-Za-z0-9_]", "_", Path(source_file).stem)

        def _load_and_preview():
            file_info = smart_load_file(con, duckdb_uri, table_name, use_llm=True)
            preview = con.execute(f'SELECT * FROM {_q(table_name)} LIMIT {int(limit)}').fetchall()
            return file_info, preview

        file_info, preview = await asyncio.to_thread(_load_and_preview)

        columns = file_info["columns"]
        row_count = file_info["row_count"]
        col_names = [c["name"] for c in columns]

        preview_records = [
            {col: _serialize_value(val) for col, val in zip(col_names, row)}
            for row in preview
        ]
        return {
            "status": "success", "source_file": source_file, "table_name": table_name,
            "columns": columns, "row_count": row_count, "preview": preview_records,
            "headers_inferred": file_info.get("headers_inferred", False),
        }
    except HTTPException:
        raise
    except Exception as e:
        return {"status": "error", "error": sanitize_error(e, logger=logger, context="etl preview")}
    finally:
        # BUG-194: the connection used to be closed only on the success path.
        if con is not None:
            con.close()


@router.post("/etl/execute")
async def etl_execute(pipeline: ETLPipelineRequest, request: Request):
    """Execute an ETL pipeline: load source → apply transforms → write destination."""
    from shared.data_utils import smart_load_file
    from shared.duckdb_factory import lock_down_connection, new_connection

    logger.info("ETL execute: pipeline='%s' source='%s' transforms=%d preview_only=%s", pipeline.name, pipeline.source_file, len(pipeline.transforms), pipeline.preview_only)

    run_id = f"etl-{int(time.time()*1000)}"
    workspace_id = current_workspace_id(request)
    await streaming_manager.publish_progress(TOPIC_ETL, run_id, f"Starting ETL pipeline '{pipeline.name}'", 0.05, workspace_id=workspace_id)

    t0 = time.perf_counter()

    # Sec-2 #36 / S45: user-supplied source_file must be sandboxed under the
    # tenant's storage namespace, and read through the active StorageBackend
    # so this works under both AURA_STORAGE_BACKEND=local and =s3 (BUG-035).
    tenant = _request_tenant(request)
    # BUG-052: the destination side used one shared, non-tenant-scoped
    # directory (only the source read above was tenant-sandboxed), so two
    # tenants colliding on the same destination_filename let either one
    # download the other's ETL output. Namespace by tenant, same
    # tenant_slug() convention as the source side and pipelines.py's own
    # BUG-051 fix.
    output_dir = tenant_output_dir(tenant)
    output_dir.mkdir(parents=True, exist_ok=True)
    backend = get_storage_backend()
    try:
        safe_name = safe_object_name(pipeline.source_file)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid source filename")
    if not await asyncio.to_thread(backend.exists, tenant, safe_name):
        raise HTTPException(status_code=404, detail="Source file not found")
    duckdb_uri = backend.duckdb_uri(tenant, safe_name)

    try:
        table_name = re.sub(r"[^A-Za-z0-9_]", "_", Path(pipeline.source_file).stem)

        # BUG fix: smart_load_file, the CREATE TABLE transform materialization,
        # DESCRIBE/preview fetchall, and the COPY ... TO writes are all
        # synchronous DuckDB/file-IO calls. On the single uvicorn worker this
        # deployment runs (see backend.md "Async safety"), running them
        # in-line here blocks every other tenant's requests for the full ETL
        # run. Offload the whole load→transform→COPY sequence to a thread,
        # mirroring dashboards.py's `_run_tile` pattern.
        def _load_source():
            return smart_load_file(con, duckdb_uri, table_name, use_llm=True)

        engine = PipelineEngine()

        def _transform(join_tables):
            # BUG-276: the source is loaded; what runs next is caller-written step SQL
            # behind a blocklist guard that a DuckDB replacement scan got past (a
            # double-quoted path, or a string literal after a comma, reads any local
            # file). Cut this connection off from the filesystem; the output is
            # written through a separate one below.
            lock_down_connection(con)

            transform_sql, _, _ = engine.build_select(con, table_name, pipeline.transforms, join_tables)
            con.execute(f"CREATE TABLE {_q(_ETL_OUTPUT)} AS {transform_sql}")
            return transform_sql

        def _write_output(file_info, healer):
            source_count = file_info["row_count"]
            source_columns = file_info["columns"]

            output_count = con.execute(f"SELECT COUNT(*) FROM {_q(_ETL_OUTPUT)}").fetchone()[0]
            output_schema = con.execute(f"DESCRIBE {_q(_ETL_OUTPUT)}").fetchall()
            output_columns = [{"name": r[0], "type": r[1]} for r in output_schema]

            preview_result = con.execute(f"SELECT * FROM {_q(_ETL_OUTPUT)} LIMIT 50").fetchall()
            col_names = [c["name"] for c in output_columns]
            preview_records = [
                {col: _serialize_value(val) for col, val in zip(col_names, row)}
                for row in preview_result
            ]

            output_path = None
            download_filename = None

            if not pipeline.preview_only:
                raw_dest = pipeline.destination_filename or f"{table_name}_transformed"
                dest_name = Path(raw_dest).stem
                fmt = pipeline.destination_format.lower()
                if fmt not in ("csv", "parquet", "json"):
                    raise HTTPException(status_code=400, detail=f"Unsupported destination format: {fmt}")

                # ADR-002 phase 2b: the rows UASR held aside are kept before the
                # destination is written, so a failed COPY cannot lose the record of them.
                if healer is not None and healer.quarantined:
                    write_quarantine(con, etl_quarantine_id(table_name), tenant)
                    healer.quarantine_table = quarantine_table_name(etl_quarantine_id(table_name))

                out = new_connection()
                try:
                    out.register(_ETL_OUTPUT, con.execute(f"SELECT * FROM {_q(_ETL_OUTPUT)}").arrow())
                    download_filename = f"{dest_name}.{fmt}"
                    output_path = str(output_dir / download_filename)
                    options = {
                        "csv": "(HEADER, DELIMITER ',')",
                        "parquet": "(FORMAT PARQUET)",
                        "json": "(FORMAT JSON, ARRAY true)",
                    }[fmt]
                    _copy_or_cleanup(out, f"COPY {_q(_ETL_OUTPUT)} TO {quote_literal(output_path)} {options}", output_path)
                finally:
                    out.close()

            return {
                "source_count": source_count,
                "source_columns": source_columns,
                "output_count": output_count,
                "output_columns": output_columns,
                "preview_records": preview_records,
                "output_path": output_path,
                "download_filename": download_filename,
            }

        con = new_connection()
        healer = None
        try:
            await streaming_manager.publish_progress(TOPIC_ETL, run_id, f"Loading source file '{pipeline.source_file}'", 0.2, workspace_id=workspace_id)
            file_info = await asyncio.to_thread(_load_source)
            # ADR-002 phase 2b ("scheduled and manual runs, ETL"): the loaded source goes
            # through UASR /uasr/heal as the caller's tenant before any transform reads
            # it, exactly as a pipeline run's sources do. HealUnavailable propagates out
            # of here, so a load UASR could not check never reaches the COPY below (fail
            # closed). A preview writes no file and is not healed, like a pipeline preview.
            if not pipeline.preview_only:
                healer = RunHealer.for_tenant(con, tenant, "service:etl", kind="etl",
                                              pipeline_id=table_name, run_id=run_id)
                await healer.heal_table(table_name, table_name)
            join_tables = await engine.load_join_sources(con, pipeline.transforms, tenant, healer)
            await streaming_manager.publish_progress(TOPIC_ETL, run_id, f"Applying {len(pipeline.transforms)} transform(s)", 0.5, workspace_id=workspace_id)
            transform_sql = await run_steps(con, lambda: _transform(join_tables))
            result = await asyncio.to_thread(_write_output, file_info, healer)
        finally:
            con.close()

        source_count = result["source_count"]
        source_columns = result["source_columns"]
        output_count = result["output_count"]
        output_columns = result["output_columns"]
        preview_records = result["preview_records"]
        download_filename = result["download_filename"]

        elapsed_ms = (time.perf_counter() - t0) * 1000

        await streaming_manager.publish_complete(TOPIC_ETL, run_id, {
            "pipeline_name": pipeline.name,
            "source_rows": source_count,
            "output_rows": output_count,
            "execution_time_ms": round(elapsed_ms, 1),
        }, workspace_id=workspace_id)

        degraded = healer is not None and healer.degraded
        return {
            # ADR-002: rows held aside or an alert make the run DEGRADED, not a success.
            "status": "degraded" if degraded else "success", "pipeline_name": pipeline.name, "run_id": run_id,
            "source": {"file": pipeline.source_file, "row_count": source_count, "columns": source_columns},
            "output": {"row_count": output_count, "columns": output_columns, "file": download_filename, "format": pipeline.destination_format},
            "transform_sql": transform_sql, "transforms_applied": len(pipeline.transforms),
            "preview": preview_records, "execution_time_ms": round(elapsed_ms, 1),
            "preview_only": pipeline.preview_only,
            "heal": healer.summary().model_dump() if healer is not None else None,
        }
    except HTTPException:
        raise
    except HealUnavailable as e:
        # Our own fail-closed message ("UASR answered HTTP 503 ...; no rows were
        # written"): it carries no internals and tells the caller why nothing was written.
        await streaming_manager.publish_error(TOPIC_ETL, run_id, str(e), workspace_id=workspace_id)
        return {"status": "error", "run_id": run_id, "error": str(e), "transform_sql": "", "preview": []}
    except Exception as e:
        # Sec-2 #16-#19: don't echo raw exception text to client OR
        # SSE stream. The full traceback is in the server log under "etl execute";
        # what the caller can act on (their own step, their own column) they are told.
        safe_message = sanitize_error(
            e, logger=logger, context=f"etl execute pipeline={pipeline.name!r}", fallback=_client_error(e))
        await streaming_manager.publish_error(TOPIC_ETL, run_id, safe_message, workspace_id=workspace_id)
        return {"status": "error", "run_id": run_id, "error": safe_message, "transform_sql": "", "preview": []}


@router.get("/etl/download/{filename}")
async def etl_download(filename: str, request: Request):
    """Download a processed ETL output file.

    BUG-052: outputs are written per-tenant (see etl_execute above,
    tenant_slug()) -- only ever look inside the requesting caller's own
    subdirectory, so this can never serve another tenant's output
    regardless of filename collisions.
    """
    output_dir = tenant_output_dir(_request_tenant(request))

    # Sec-2 #37-#38: inline sanitizer at the FileResponse sink. The
    # `realpath + startswith` pattern is the canonical CodeQL
    # py/path-injection sanitizer that the standard query model
    # recognises directly (no intermediate variable, comparison in
    # the same `if`).
    if (not filename) or os.path.isabs(filename) or any(p == ".." for p in Path(filename).parts):
        raise HTTPException(status_code=400, detail="Invalid filename")
    output_dir_real = os.path.realpath(str(output_dir)) + os.sep
    file_path_str = os.path.realpath(os.path.join(output_dir_real, filename))
    if not file_path_str.startswith(output_dir_real):
        raise HTTPException(status_code=400, detail="Invalid filename")
    file_path = Path(file_path_str)

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Output file not found")

    media_types = {".csv": "text/csv", ".parquet": "application/octet-stream", ".json": "application/json"}
    media_type = media_types.get(file_path.suffix.lower(), "application/octet-stream")
    return FileResponse(path=file_path_str, filename=file_path.name, media_type=media_type)


@router.post("/etl/natural-language")
async def etl_from_natural_language(req: ETLNaturalLanguageRequest, request: Request):
    """Use LLM to build transform steps from a natural language instruction."""
    from shared.data_utils import smart_load_file
    from shared.duckdb_factory import new_connection
    from shared.llm_provider import get_llm

    # Sec-2 #39 / S45: source_file is user-supplied; sandbox under the
    # tenant's storage namespace and read through the active StorageBackend
    # so this works under both AURA_STORAGE_BACKEND=local and =s3 (BUG-035).
    tenant = _request_tenant(request)
    backend = get_storage_backend()
    try:
        safe_name = safe_object_name(req.source_file)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid source filename")
    if not await asyncio.to_thread(backend.exists, tenant, safe_name):
        raise HTTPException(status_code=404, detail="Source file not found")
    duckdb_uri = backend.duckdb_uri(tenant, safe_name)

    con = None
    try:
        con = new_connection()
        table_name = re.sub(r"[^A-Za-z0-9_]", "_", Path(req.source_file).stem)

        def _load_and_sample():
            file_info = smart_load_file(con, duckdb_uri, table_name, use_llm=True)
            sample = con.execute(f"SELECT * FROM {_q(table_name)} LIMIT 5").fetchall()
            return file_info, sample

        file_info, sample = await asyncio.to_thread(_load_and_sample)
        schema_rows = [(c["name"], c["type"]) for c in file_info["columns"]]
        col_names = [c["name"] for c in file_info["columns"]]
        sample_records = [dict(zip(col_names, row)) for row in sample]
        schema_text = ", ".join(f"{r[0]} ({r[1]})" for r in schema_rows)
    except Exception as e:
        # Sec-3 #18: f"{e}" leaks server-side paths + duckdb internals
        # straight into the response body. sanitize_error logs the full
        # detail server-side and returns the curated message for
        # AuraError subclasses / a generic fallback otherwise.
        return {
            "status": "error",
            "error": sanitize_error(
                e, logger=logger,
                context="etl suggest source-read",
                fallback="Failed to read source",
            ),
            "transforms": [],
        }
    finally:
        # BUG-194: closed on every path, not only when the read succeeded.
        if con is not None:
            con.close()

    llm = await asyncio.to_thread(get_llm)

    prompt = f"""You are a data transformation expert. Given a source table schema and user instruction,
generate a list of ETL transform steps as JSON.

SOURCE TABLE: {table_name}
COLUMNS: {schema_text}
SAMPLE DATA (first 5 rows): {json.dumps(sample_records[:3], default=str)}

USER INSTRUCTION: {req.instruction}

IMPORTANT: Always enclose ALL table and column names in double quotes.

Return ONLY a JSON array of transform step objects. Each step has:
- "type": one of the types below
- "description": what this step does
- "config": the settings listed for that type, under exactly these names

{STEP_TYPES_DOC}

Return ONLY the JSON array, no markdown, no explanation."""

    transforms = []
    llm_error = None
    if await asyncio.to_thread(llm.is_available):
        try:
            parsed = await asyncio.to_thread(llm.generate_json, prompt)
            if isinstance(parsed, list):
                transforms = parsed
            elif isinstance(parsed, dict) and "transforms" in parsed:
                transforms = parsed["transforms"]
        except Exception as e:
            # Sec-2 #18: llm_error flows through to a client-visible
            # `error_message` field below; never put the raw LLM
            # provider exception there (it can contain API keys in
            # the traceback formatting).
            llm_error = sanitize_error(e, logger=logger, context="etl natural-language LLM call")
    else:
        llm_error = "No LLM provider available"

    if not transforms:
        return {"status": "error", "error": f"LLM failed: {llm_error or 'it returned no steps'}", "source_file": req.source_file, "instruction": req.instruction, "transforms": [], "schema": [{"name": r[0], "type": r[1]} for r in schema_rows]}

    return {"status": "success", "source_file": req.source_file, "instruction": req.instruction, "transforms": transforms, "schema": [{"name": r[0], "type": r[1]} for r in schema_rows]}
