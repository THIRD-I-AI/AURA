"""Why a database connection failed, in a sentence for the person who entered it (BUG-678).

Only these sentences reach a user. The driver's own text stays in the log: it can name hosts, users and files."""
from __future__ import annotations

import errno
import socket
import ssl

CONNECT_TIMEOUT_S = 10

UNKNOWN = "The connection failed. The details are in AURA's server log."

_LOGIN = "The server refused the user name or the password."
_NO_DATABASE = "The server has no database with this name."
_NO_RIGHT = "This user may not open this database."
_FULL = "The server has no free connection left."
_HUNG_UP = "The server closed the connection without an answer. It may not accept AURA's address, or is not a database."
_PLAIN_ONLY = "The server offers no encrypted connection."

# By PostgreSQL's SQLSTATE and by the error number of MySQL and its driver.
_BY_CODE = {
    "28P01": _LOGIN,
    "1045": _LOGIN,
    "28000": "The server does not let this user in. It may not know the name, or accepts it only from other "
             "addresses or with encryption.",
    "1130": "The server does not accept connections from AURA's address.",
    "3159": "The server accepts only encrypted connections.",
    "3D000": _NO_DATABASE,
    "1049": _NO_DATABASE,
    "42501": _NO_RIGHT,
    "1044": _NO_RIGHT,
    "53300": _FULL,
    "1040": _FULL,
    "57P03": "The server is starting or shutting down. Try again in a moment.",
    "08003": _HUNG_UP,
    "1235": "The server cannot be set to read-only, and AURA reads in no other way.",
    "2013": _HUNG_UP,
    "2026": _PLAIN_ONLY,
}


def why_connect_failed(exc: BaseException, *, encrypted: bool) -> str:
    if isinstance(exc.__cause__, OSError):  # aiomysql raises its error 2003 from every network error
        exc = exc.__cause__
    if isinstance(exc, TimeoutError):
        return (f"The server did not answer within {CONNECT_TIMEOUT_S} seconds. Check the address and the port, "
                "and whether its firewall lets AURA in.")
    if isinstance(exc, socket.gaierror):
        return "The server's name could not be found. Check how it is written."
    if isinstance(exc, ConnectionRefusedError):
        return "Nothing accepts connections at this address and port."
    if isinstance(exc, ssl.SSLCertVerificationError):
        return ("The server's certificate is for another name, has expired, or comes from an authority that AURA "
                "does not know.")
    if isinstance(exc, ssl.SSLError):
        return "The encrypted connection could not be set up."
    if isinstance(exc, OSError) and exc.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.EADDRNOTAVAIL):
        return ("AURA's network has no way to this address. If the database has only an IPv6 address, "
                "enter one that also has IPv4.")
    if "rejected SSL upgrade" in str(exc):  # asyncpg, also for an answer that no PostgreSQL server gives
        return _PLAIN_ONLY if encrypted else "What answers at this address is not a PostgreSQL server."
    if isinstance(exc, ConnectionError):
        return _HUNG_UP
    # MySQL's own number first: its driver gives an SQL state too since PyMySQL 1.2, a vaguer one ("HY000" for most).
    codes = str(next(iter(exc.args), None)), str(getattr(exc, "sqlstate", None))
    return next((_BY_CODE[code] for code in codes if code in _BY_CODE), UNKNOWN)
