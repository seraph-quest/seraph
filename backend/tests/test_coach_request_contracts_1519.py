"""#1519 Coach request bodies: the wire behaviour every body-reading route keeps.

These pins were written against the handlers that parsed their own raw request
(``_private_json`` and the Keel file stream) before the bodies were declared in
the contract, and they must keep passing unchanged afterwards. They fix what a
client observes for a refused body: the exact status and ``detail`` code, the
media-type rule (only ``application/json``, parameters allowed; no ``+json``
suffix types), the inclusive byte limit of each route, private validation errors
that echo no input, and the order of the checks (authentication, then the Coach
capability, then the body). No body here is valid, so no route reaches the
journal writer or the conversation runner, and no inference transport is used.
"""

import pytest
from httpx import ASGITransport, AsyncClient

from config.settings import settings
from tests.support.application import serving_app
from tests.test_coach_keel_import import coach_owners  # noqa: F401 - shared fixture

# Every JSON body route, its byte limit as the handlers enforce it today, and one
# well-formed body of the right media type that fails validation.
JSON_BODY_ROUTES = [
    ("PUT", "/api/coach/evidence/settings/goals", 1024),
    ("POST", "/api/coach/journal/search", 4096),
    ("POST", "/api/coach/journal/records", 65536),
    ("PUT", "/api/coach/journal/records/pn_1", 65536),
    ("POST", "/api/coach/journal/records/pr_1/practice", 16384),
    ("POST", "/api/coach/journal/records/pr_1/outcome", 16384),
    ("POST", "/api/coach/journal/activity", 1024),
    ("PUT", "/api/coach/journal/checkins/preferences", 1024),
    ("PUT", "/api/coach/journal/rhythm", 4096),
    ("POST", "/api/coach/conversation/proposals/pp_1/confirm", 512),
    ("POST", "/api/coach/conversation/turns", 64_000),
]
KEEL_FILE_LIMIT = 32 * 1024 * 1024
_IDS = [f"{method} {path}" for method, path, _ in JSON_BODY_ROUTES]


def _code(code: str) -> dict:
    return {"detail": {"code": code}}


def _client(token: str) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=serving_app()), base_url="http://test",
        headers={"origin": "http://localhost:3001"},
        cookies={settings.operator_auth_cookie_name: token},
    )


@pytest.fixture
async def coach_client(coach_owners, monkeypatch):  # noqa: F811 - pytest fixture injection
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    async with _client("coach-test-token-0") as client:
        yield client


async def _anonymous(method: str, path: str, **kwargs):
    async with _client("not-a-session") as client:
        return await client.request(method, path, **kwargs)


@pytest.mark.parametrize(("method", "path", "limit"), JSON_BODY_ROUTES, ids=_IDS)
async def test_json_body_routes_keep_their_media_type_rule(coach_client, method, path, limit):
    for content_type in (None, "text/plain", "application/problem+json", "application/x-www-form-urlencoded"):
        headers = {} if content_type is None else {"content-type": content_type}
        refused = await coach_client.request(method, path, content=b"{}", headers=headers)
        assert (refused.status_code, refused.json()) == (415, _code("coach_json_required")), (content_type, refused.text)
    # Media-type parameters are allowed and the type is matched case-insensitively.
    for content_type in ("application/json; charset=utf-8", "Application/JSON"):
        invalid = await coach_client.request(method, path, content=b"[]", headers={"content-type": content_type})
        assert (invalid.status_code, invalid.json()) == (422, _code("coach_request_invalid")), content_type


@pytest.mark.parametrize(("method", "path", "limit"), JSON_BODY_ROUTES, ids=_IDS)
async def test_json_body_routes_keep_their_inclusive_byte_limit(coach_client, method, path, limit):
    json_type = {"content-type": "application/json"}
    at_limit = await coach_client.request(method, path, content=b" " * limit, headers=json_type)
    assert (at_limit.status_code, at_limit.json()) == (422, _code("coach_request_invalid"))
    over_limit = await coach_client.request(method, path, content=b" " * (limit + 1), headers=json_type)
    assert (over_limit.status_code, over_limit.json()) == (413, _code("coach_request_too_large"))


@pytest.mark.parametrize(("method", "path", "limit"), JSON_BODY_ROUTES, ids=_IDS)
async def test_json_body_routes_refuse_invalid_bodies_privately(coach_client, method, path, limit):
    secret = "private-journal-text-that-must-not-echo"
    for content in (b"", b"{", b"null", b'"text"', b"[1, 2]", f'{{"unexpected_field": "{secret}"}}'.encode()):
        refused = await coach_client.request(method, path, content=content, headers={"content-type": "application/json"})
        assert (refused.status_code, refused.json()) == (422, _code("coach_request_invalid")), content
        assert secret not in refused.text


@pytest.mark.parametrize(("method", "path", "limit"), JSON_BODY_ROUTES, ids=_IDS)
async def test_json_body_routes_check_authentication_and_capability_before_the_body(
    coach_client, method, path, limit, monkeypatch,
):
    from src.runtime_plugins.coach_seam import coach_seam

    anonymous = await _anonymous(method, path, content=b" " * (limit + 1), headers={"content-type": "text/plain"})
    assert anonymous.status_code == 401, anonymous.text

    monkeypatch.setattr(coach_seam, "_journal_attached", False)
    for content, content_type in ((b"{}", "text/plain"), (b" " * (limit + 1), "application/json"), (b"{", "application/json")):
        unavailable = await coach_client.request(method, path, content=content, headers={"content-type": content_type})
        assert unavailable.status_code == 503, (content_type, unavailable.text)
        assert unavailable.json()["detail"]["code"] == "capability_provider_failed"


async def test_keel_import_keeps_its_binary_body_rule(coach_client, monkeypatch):
    from src.runtime_plugins.coach_seam import coach_seam

    path = "/api/coach/journal/import-keel"
    for content_type in (None, "application/json", "text/plain", "multipart/form-data"):
        headers = {} if content_type is None else {"content-type": content_type}
        refused = await coach_client.post(path, content=b"SQLite format 3\x00", headers=headers)
        assert (refused.status_code, refused.json()) == (415, _code("coach_keel_binary_file_required")), content_type

    too_large = await coach_client.post(
        path, content=b"\x00" * (KEEL_FILE_LIMIT + 1), headers={"content-type": "application/octet-stream; x=1"},
    )
    assert (too_large.status_code, too_large.json()) == (413, _code("coach_keel_file_too_large"))
    # Exactly the limit is read and handed to the importer, which refuses a non-SQLite file.
    at_limit = await coach_client.post(
        path, content=b"\x00" * KEEL_FILE_LIMIT, headers={"content-type": "Application/Octet-Stream"},
    )
    assert at_limit.status_code == 422, at_limit.text
    assert at_limit.json()["detail"]["code"] != "coach_keel_file_too_large"

    anonymous = await _anonymous("POST", path, content=b"x", headers={"content-type": "text/plain"})
    assert anonymous.status_code == 401, anonymous.text
    monkeypatch.setattr(coach_seam, "_journal_attached", False)
    unavailable = await coach_client.post(path, content=b"x", headers={"content-type": "text/plain"})
    assert unavailable.status_code == 503, unavailable.text
    assert unavailable.json()["detail"]["code"] == "capability_provider_failed"
