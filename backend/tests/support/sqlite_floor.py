"""The oldest SQLite the backend must run on, enforced in every test database.

The backend Docker image (``python:3.12-slim-bookworm`` underneath the uv
image) links Debian bookworm's SQLite 3.40.1. Development machines and the
test server usually have a newer SQLite, so SQL that calls a function added
after 3.40.1 passes the tests and then fails in the container. ``octet_length``
(3.43) did exactly that: the audio documentary cleanup failed at every
container start.

``shadow_functions_newer_than_floor`` registers a failing user function under
each name below on a test connection. SQLite looks up connection functions
before its built-ins, so a query that calls one fails in the tests the same way
it fails on 3.40.1. Raise ``FLOOR`` and drop names only when the image's SQLite
really is newer.

Limits: this covers function names only, not newer syntax or argument forms
(an ``ORDER BY`` inside an aggregate, or ``json_valid`` with a second
argument). Only engines built by ``create_test_database`` are shadowed; tests
that build their own engine are not, which ``calls_newer_than_floor`` over
``backend/src`` covers in part.
"""
from __future__ import annotations

import re
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

FLOOR = "3.40.1"

# SQL functions SQLite added after 3.40.1, with the release that added them.
FUNCTIONS_NEWER_THAN_FLOOR: dict[str, str] = {
    "unhex": "3.41.0",
    "json_error_position": "3.42.0",
    "octet_length": "3.43.0",
    "timediff": "3.43.0",
    "concat": "3.44.0",
    "concat_ws": "3.44.0",
    "string_agg": "3.44.0",
    "jsonb": "3.45.0",
    "jsonb_array": "3.45.0",
    "jsonb_extract": "3.45.0",
    "jsonb_group_array": "3.45.0",
    "jsonb_group_object": "3.45.0",
    "jsonb_insert": "3.45.0",
    "jsonb_object": "3.45.0",
    "jsonb_patch": "3.45.0",
    "jsonb_remove": "3.45.0",
    "jsonb_replace": "3.45.0",
    "jsonb_set": "3.45.0",
    "json_pretty": "3.46.0",
    "unistr": "3.50.0",
    "unistr_quote": "3.50.0",
}


def _unavailable(*_args):
    raise RuntimeError(f"SQL function newer than the image's SQLite {FLOOR}")


def _shadow(dbapi_connection, _connection_record) -> None:
    for name in FUNCTIONS_NEWER_THAN_FLOOR:
        dbapi_connection.create_function(name, -1, _unavailable)


def shadow_functions_newer_than_floor(database_engine: AsyncEngine) -> None:
    """Make every new connection of ``database_engine`` refuse post-floor functions."""
    event.listen(database_engine.sync_engine, "connect", _shadow)


_CALL = re.compile(r"\b(?:func\.)?(" + "|".join(sorted(FUNCTIONS_NEWER_THAN_FLOOR, key=len, reverse=True))
                   + r")\b\s*\(")


def calls_newer_than_floor(source: str) -> list[str]:
    """Names of post-floor SQL functions that ``source`` appears to call."""
    return [match.group(1) for match in _CALL.finditer(source)]


def backend_source_files() -> list[Path]:
    return sorted((Path(__file__).resolve().parents[2] / "src").rglob("*.py"))
