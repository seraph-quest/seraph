"""The backend's SQL must run on the image's SQLite 3.40.1 (see tests/support/sqlite_floor.py)."""
import sqlite3

import pytest
from sqlalchemy import text

from tests.support.sqlite_floor import (
    FLOOR,
    FUNCTIONS_NEWER_THAN_FLOOR,
    backend_source_files,
    calls_newer_than_floor,
)


def test_backend_source_calls_no_sql_function_newer_than_the_image_sqlite():
    found = {}
    for path in backend_source_files():
        names = calls_newer_than_floor(path.read_text(encoding="utf-8"))
        if names:
            found[str(path)] = sorted(set(names))
    assert found == {}, (
        f"These SQL functions are newer than the backend image's SQLite {FLOOR}: {found}. "
        "Use an expression that SQLite 3.40.1 supports, such as length(CAST(x AS BLOB)) for octet_length(x).")


def test_scanner_recognises_raw_and_sqlalchemy_calls():
    assert calls_newer_than_floor("SELECT octet_length(id), length(x)") == ["octet_length"]
    assert calls_newer_than_floor("func.concat_ws(',', a)") == ["concat_ws"]
    assert calls_newer_than_floor("func.length(cast(c, LargeBinary))") == []


@pytest.mark.parametrize("name", sorted(FUNCTIONS_NEWER_THAN_FLOOR))
async def test_test_database_refuses_functions_newer_than_floor(async_db, name):
    async with async_db() as db:
        with pytest.raises(Exception, match="user-defined function raised exception"):
            await db.execute(text(f"SELECT {name}('x')"))


async def test_test_database_keeps_functions_the_floor_has(async_db):
    async with async_db() as db:
        row = (await db.execute(text(
            "SELECT length(CAST('é' AS BLOB)), iif(1, 'a', 'b'), json_extract('{\"a\": 1}', '$.a')"))).one()
    assert tuple(row) == (2, "a", 1)


# Values and the byte counts octet_length gives for them (SQLite 3.43+ docs):
# text counts UTF-8 bytes including any NUL, numbers count their text form.
BYTE_LENGTH_CASES = [
    (None, None),
    ("", 0),
    ("abc", 3),
    ("é", 2),
    ("日本", 6),
    ("\U0001F600", 4),
    ("a\x00b", 3),
    (12, 2),
    (1.5, 3),
    (b"\x00\xff", 2),
]


@pytest.mark.parametrize("value,expected", BYTE_LENGTH_CASES)
def test_cast_blob_length_counts_bytes_like_octet_length(value, expected):
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE TABLE t (v)")
        connection.execute("INSERT INTO t VALUES (?)", (value,))
        assert connection.execute("SELECT length(CAST(v AS BLOB)) FROM t").fetchone()[0] == expected
        if sqlite3.sqlite_version_info >= (3, 43, 0):
            assert connection.execute("SELECT octet_length(v) FROM t").fetchone()[0] == expected
    finally:
        connection.close()
