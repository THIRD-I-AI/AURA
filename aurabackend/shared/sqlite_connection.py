"""The connection that AURA opens its own SQLite databases with."""
import sqlite3
import weakref
from typing import Any, Dict


class SQLiteConnection(sqlite3.Connection):
    """A connection that lets go of its file when it is closed (BUG-736).

    Python's own ``close()`` leaves a connection open in the background for as long as one of its cursors has not read to
    its end. A request that is cancelled while it reads leaves such a cursor to the garbage collector, and until that
    comes by, every write to the database fails with "database is locked"."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._cursors: "weakref.WeakSet[sqlite3.Cursor]" = weakref.WeakSet()

    def cursor(self, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
        cursor = super().cursor(*args, **kwargs)
        self._cursors.add(cursor)
        return cursor

    def close(self) -> None:
        for cursor in list(self._cursors):
            cursor.close()
        self._cursors.clear()
        super().close()


def connect_args(url: str) -> Dict[str, Any]:
    """What ``create_async_engine`` needs to open the database at ``url`` this way (nothing for PostgreSQL)."""
    return {"factory": SQLiteConnection, "check_same_thread": False} if url.startswith("sqlite") else {}
