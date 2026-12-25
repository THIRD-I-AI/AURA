"""BUG-670: PostgreSQL's driver refuses a time that carries a zone for a column without one.

The code writes `datetime.now(timezone.utc)`; SQLite drops the zone in silence, so every
test passed while registering an account on the documented PostgreSQL install answered 500
("can't subtract offset-naive and offset-aware datetimes"). Each time column must either
be declared with a zone or drop it on the way in.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.dialects.postgresql import asyncpg

import evolution.models  # noqa: F401  (these four add their tables to a Base below)
import metadata_store.models  # noqa: F401
import shared.approval_chains  # noqa: F401
import uasr.models  # noqa: F401
from api_gateway.persistence import Base as GatewayBase
from metadata_store.db import Base as MetadataBase
from metadata_store.db import NaiveUTCDateTime
from scheduler_service.models import Base as SchedulerBase
from shared.audit_ledger import Base as LedgerBase

_PG = asyncpg.dialect()
_BASES = (MetadataBase, GatewayBase, SchedulerBase, LedgerBase)
_TIME_COLUMNS = [
    column for base in _BASES for table in base.metadata.sorted_tables for column in table.columns
    if column.type.compile(_PG).startswith("TIMESTAMP")
]


def test_the_time_columns_were_found():
    tables = {column.table.name for column in _TIME_COLUMNS}
    assert {"users", "evolution_system_log", "uasr_recovery_records", "gateway_share_tokens", "scheduled_jobs"} <= tables, sorted(tables)


@pytest.mark.parametrize("column", _TIME_COLUMNS, ids=str)
def test_postgres_takes_the_time_the_code_writes(column):
    to_driver = column.type.dialect_impl(_PG).bind_processor(_PG) or (lambda value: value)
    sent = to_driver(datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc))
    has_zone = column.type.compile(_PG) == "TIMESTAMP WITH TIME ZONE"
    assert has_zone or sent.tzinfo is None


def test_a_time_in_another_zone_is_stored_as_the_same_moment():
    central = datetime(2026, 12, 24, 3, 0, tzinfo=timezone(timedelta(hours=-6)))
    assert NaiveUTCDateTime().process_bind_param(central, _PG) == datetime(2026, 12, 24, 9, 0)
