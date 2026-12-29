from __future__ import annotations

import logging
import os
from datetime import timezone
from pathlib import Path
from typing import AsyncGenerator

from sqlalchemy import DateTime, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.types import TypeDecorator

from shared.sqlite_connection import connect_args


def _default_sqlite_path() -> str:
    base_dir = Path(os.getenv("AURA_DATA_DIR", Path(__file__).resolve().parent / ".." / "data"))
    base_dir.mkdir(parents=True, exist_ok=True)
    return f"sqlite+aiosqlite:///{(base_dir / 'metadata.db').resolve()}"


DATABASE_URL = os.getenv("METADATA_DATABASE_URL", _default_sqlite_path())
ECHO_SQL = os.getenv("METADATA_SQL_ECHO", "false").lower() == "true"


class Base(DeclarativeBase):
    pass


class NaiveUTCDateTime(TypeDecorator):
    """A TIMESTAMP WITHOUT TIME ZONE column that also accepts aware datetimes.

    BUG-463: the model defaults and the write paths use ``datetime.now(timezone.utc)``,
    and asyncpg refuses an aware value for a naive column, so on the Postgres stack
    every drift event and recovery record insert (and every approve/reject) failed.
    BUG-670: so did registering an account, for the tables in ``metadata_store``.
    Same fix as BUG-356 in the scheduler. Values are stored and read back as naive
    UTC, as before, so there is no migration and readers (e.g. the approval reaper,
    which compares against a naive now) are unchanged.
    """

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is not None and value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        engine_kwargs: dict = {}
        if not DATABASE_URL.startswith("sqlite"):
            # aiosqlite doesn't accept pool sizing/health-check kwargs —
            # only apply them to real connection-pooled backends (Postgres).
            engine_kwargs.update(
                pool_pre_ping=True,
                pool_size=10,
                max_overflow=20,
                pool_recycle=1800,
            )
        _engine = create_async_engine(
            DATABASE_URL, echo=ECHO_SQL, future=True, connect_args=connect_args(DATABASE_URL), **engine_kwargs)
        if DATABASE_URL.startswith("sqlite"):
            # busy_timeout: a concurrent writer past the driver default gets
                # `database is locked` as a raw 500; this makes it WAIT instead.
                # journal_mode=WAL was tried here and REVERTED: WAL is a property
                # of the database FILE, not the connection, and its snapshot-read
                # semantics made a just-written row invisible to another
                # connection — which surfaced as a job 404 (KeyError: 'state')
                # and a changed artifact hash in the full-suite run.
            # default waits up to 5s instead of raising a raw
            # "database is locked" 500.
            from sqlalchemy import event

            @event.listens_for(_engine.sync_engine, "connect")
            def _set_sqlite_pragma(dbapi_conn, _record):
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA busy_timeout=5000")
                cur.close()
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(get_engine(), expire_on_commit=False)
    return _session_factory


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    session_factory = get_session_factory()
    async with session_factory() as session:
        try:
            yield session
        finally:
            await session.close()


async def init_db() -> None:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    # BUG-385: users.email had no unique constraint, so two concurrent registrations
    # of one address both passed the existence check and created two accounts.
    # create_all never alters an existing table, so the index is added here; if
    # older duplicates block it, startup continues and says so.
    try:
        async with engine.begin() as conn:
            await conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_users_email_lower ON users (lower(email))"))
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).warning(
            "Could not add the unique index on users.email (existing duplicates?): %s", exc)
