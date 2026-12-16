"""The shared canonicalization owner (#1587): digest bytes are durable and unchanged.

Durable receipts, job digests and evidence dependencies all hash the same
canonical JSON bytes.  The digests below were captured from the pre-move
``src.workflows.job_runtime`` helpers; the move to ``src.utils.canonical``
must keep every byte identical, and the old private names stay aliases of
the owner's functions so existing import sites keep working.
"""
from datetime import datetime, timedelta, timezone

from src.utils.canonical import as_utc, canonical, digest, utc_now
from src.workflows import job_runtime
from tests.support.clock import fake_clock  # noqa: F401 - fixtures

# (value, pinned SHA-256 hex) captured before the #1587 move.
_PINNED_DIGESTS = [
    (None, "74234e98afe7498fb5daf1f36ac2d78acc339464f950703b8c019892f982b90b"),
    (True, "b5bea41b6c623f7c09f1bf24dcae58ebab3c0cdd90ad966bc43a45b44867e12b"),
    (False, "fcbcf165908dd18a9e49f7ff27810176db8e9f63b4352213741664245224f8aa"),
    (0, "5feceb66ffc86f38d952786c6d696c79c2dbc239dd4e91b46729d73a27fb57e9"),
    (-1, "1bad6b8cf97131fceab8543e81f7757195fbb1d36b376ee994ad1cf17699c464"),
    (3.5, "8a199b120cf400d69c300e1dd6eacdc8b0002353e3044bbab21e0125b32c9fd6"),
    ("", "12ae32cb1ec02d01eda3581b127c1fee3b0dc53572ed6baf239721a03d82e126"),
    ("plain", "945603a8f587786b463c3f94fce115c0fae88fac2728cc96ddf5981cf7f61741"),
    ("héllo — 日本語", "e9e7f55a3d0dc5aba5f7f9463d7ac5c55a62b63371fdc16fde0eafc1de614118"),
    ([], "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"),
    ({}, "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"),
    ([1, 2, 3], "a615eeaee21de5179de080de8c3052c8da901138406ba71c38c032845f7d54f4"),
    ({"b": 1, "a": [1, 2, {"z": None, "y": True}], "c": "text"},
     "187c82fb83714c78ebce132592c0de1dfc3e2263e6fc99ff5afb460ce28add90"),
    ({"z": {"y": {"x": 1}}}, "da325652a41907c7811b43209c06ae0157b78541b3fee99cd74d63b5d44d9472"),
    ((1, "two"), "2b62e26ccd8788747af18b7fd253ff298db1b5173be973a73fa22721905468d5"),
    (b"raw-bytes", "e5cd5ede2197a9060cbebd29eab9699f4d65ba43838a66f9f0f9df279a5e1cd8"),
    (datetime(2026, 1, 2, 3, 4, 5), "a98fa9cbe0208d572f8bc66a73c95eb9baa5550e0a67115458c9c0f004308fdc"),
    (datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
     "cde9b11610ebcac87928a4b663774e4c999dd411c4769c81ad676b97834e5579"),
    ({"ключ": "значение", "emoji": "🌍", "nested": {"deep": [None, False, 1.0]}},
     "6284aff05e2122e4fcccd4fab2003b5ffd9aad1ababe7f36b2d58e1d24c5db16"),
]


def test_digest_bytes_are_unchanged_by_the_move():
    """Every pinned digest still hashes to the same hex after the relocation."""
    for value, expected in _PINNED_DIGESTS:
        assert digest(value) == expected


def test_canonical_text_is_pinned_byte_for_byte():
    """Sorted keys, tight separators, ASCII-safe escaping and the ``str`` fallback."""
    assert canonical({"b": 1, "a": [1, 2, {"z": None, "y": True}], "c": "text"}) == (
        '{"a":[1,2,{"y":true,"z":null}],"b":1,"c":"text"}')
    assert canonical("héllo — 日本語") == '"h\\u00e9llo \\u2014 \\u65e5\\u672c\\u8a9e"'
    assert canonical(b"raw-bytes") == '"b\'raw-bytes\'"'


def test_job_runtime_keeps_the_old_names_as_aliases():
    """Existing ``from src.workflows.job_runtime import _digest`` sites keep working."""
    assert job_runtime._digest is digest
    assert job_runtime._canonical is canonical
    assert job_runtime._as_utc is as_utc
    assert job_runtime._utc_now is utc_now


def test_as_utc_normalizes_to_aware_utc():
    assert as_utc(None) is None
    assert as_utc("2026-01-02T03:04:05Z") == datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    assert as_utc("2026-01-02T03:04:05") == datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    naive = datetime(2026, 1, 2, 3, 4, 5)
    assert as_utc(naive) == naive.replace(tzinfo=timezone.utc)
    shifted = as_utc("2026-01-02T03:04:05.500000+02:00")
    # An aware non-UTC offset is preserved, not rewritten to UTC.
    assert shifted is not None and shifted.utcoffset() == timedelta(hours=2)
    try:
        as_utc("not-a-timestamp")
    except ValueError as exc:
        assert str(exc) == "deadline_at must be an ISO timestamp"
    else:
        raise AssertionError("a non-ISO deadline must be refused")


def test_utc_now_reads_the_process_clock(fake_clock):
    """Wall time comes from the seam: the clock moves only when advanced."""
    before = utc_now()
    assert before.tzinfo is not None and before.utcoffset() == timedelta(0)
    fake_clock.advance(3600)
    after = utc_now()
    assert after - before == timedelta(hours=1)
