"""#1553 M1: the route snapshot proof for the connector-SDK migration.

M1 registers the Gmail, Calendar, GitHub and Forgejo manifests (``CONNECTOR_PROVIDERS``,
the reviewed profile's ``providers`` config and the composition dump) under the
wrap-don't-rewrite rule: no route, owner, consent, ledger, deep link or transport
code changes. This test is the acceptance proof that the operator-visible routes
are untouched:

* the route table of the four connectors is pinned exactly (``route_table_m1.json``),
  so a route added, removed or renamed fails the test;
* a representative set of routes is exercised with fake inputs — the explicit test
  operator identity and this test's own empty database — and answers byte-for-byte
  the same for the same fake inputs across repeated calls;
* the Mail connections list answers the empty-database shape it always answered.

Deterministic: fakes only, no network, no live provider, no model call, no clock.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import pytest_asyncio

from config.settings import settings
from src.db.models import OperatorSession
from tests.support.network import deny_sockets  # noqa: F401 - fixture

ORIGIN_HEADERS = {"origin": "http://localhost:3001"}
TEST_SESSION_ID = "test-auth-bypass"
ROUTE_TABLE_FIXTURE = Path(__file__).parent / "fixtures" / "connectors" / "route_table_m1.json"
CONNECTOR_PREFIXES = ("/api/capabilities/mail", "/api/calendar", "/api/capabilities/calendar",
                      "/api/governed-schedules", "/api/capabilities/github", "/api/capabilities/forgejo")

# Representative routes exercised with fake inputs; every one is in the pinned table and
# answers from this test's database only (no provider contact, no clock).
SNAPSHOT_ROUTES = (
    "/api/capabilities/mail/connections",
    "/api/capabilities/mail/read-consents",
    "/api/capabilities/mail/reply-profiles",
    "/api/capabilities/mail/watches",
    "/api/calendar/connections",
    "/api/governed-schedules",
    "/api/capabilities/calendar/reschedule/profiles",
    "/api/capabilities/calendar/reschedule/consents",
    "/api/capabilities/forgejo/connection",
    "/api/capabilities/github/connection",
    "/api/capabilities/github/project-source",
)

pytestmark = pytest.mark.usefixtures("deny_sockets")


@pytest.fixture(autouse=True)
def test_operator_identity(monkeypatch):
    """The explicit test identity the route contract tests use; never a production ingress."""
    monkeypatch.setattr(settings, "deployment_environment", "test")
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", True)
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test,localhost,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN_HEADERS["origin"])
    monkeypatch.setattr(settings, "operator_auth_cookie_secure", False)


@pytest_asyncio.fixture
async def bypass_operator_session(async_db):
    """Seed the session row backing the synthetic test identity the routes admit."""
    now = datetime.now(timezone.utc)
    async with async_db() as db:
        db.add(OperatorSession(id=TEST_SESSION_ID, token_hash="m1-route-snapshot-token-hash",
                               last_seen_at=now, idle_expires_at=now + timedelta(hours=1),
                               absolute_expires_at=now + timedelta(hours=1)))


def test_the_four_connector_route_table_is_pinned_exactly(app):
    live = sorted(
        (method, route.path)
        for route in app.routes
        for method in sorted((getattr(route, "methods", None) or set()) - {"HEAD", "OPTIONS"})
        if any(route.path.startswith(prefix) for prefix in CONNECTOR_PREFIXES)
    )
    pinned = [tuple(item) for item in json.loads(ROUTE_TABLE_FIXTURE.read_text())]
    assert live == pinned


async def test_every_snapshot_route_answers_byte_for_byte_the_same_for_the_same_inputs(client, bypass_operator_session):
    for path in SNAPSHOT_ROUTES:
        first = await client.get(path, headers=ORIGIN_HEADERS)
        second = await client.get(path, headers=ORIGIN_HEADERS)
        assert first.status_code == second.status_code, path
        assert first.content == second.content, path


async def test_the_mail_connections_list_answers_the_empty_database_shape(client, bypass_operator_session):
    response = await client.get("/api/capabilities/mail/connections", headers=ORIGIN_HEADERS)
    assert response.status_code == 200
    assert response.json() == {"connections": []}