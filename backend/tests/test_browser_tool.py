"""Tests for browse_webpage tool runtime integration coverage."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from config.settings import settings
from src.audit.repository import audit_repository
from src.audit.runtime import reset_integration_timeout_rate_limit_state
from src.tools.browser_tool import browse_webpage
from src.tools.browser_tool import _route_guarded_browser_request
from tests.support.network import deny_sockets, fixture_dns  # noqa: F401 - fixtures

# browse_webpage and its route guard check URLs with resolve_dns=True;
# fixture_dns answers with a public address. Tests of private resolution
# patch getaddrinfo themselves on top of it (#1496).
pytestmark = pytest.mark.usefixtures("fixture_dns")


class _ImmediateFuture:
    def __init__(self, value):
        self._value = value

    def result(self):
        return self._value


class _ImmediateExecutor:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def submit(self, fn, *args, **kwargs):
        return _ImmediateFuture(fn(*args, **kwargs))


@pytest.fixture(autouse=True)
def reset_browser_site_policy():
    original_allowlist = settings.browser_site_allowlist
    original_blocklist = settings.browser_site_blocklist
    settings.browser_site_allowlist = ""
    settings.browser_site_blocklist = ""
    reset_integration_timeout_rate_limit_state()
    yield
    settings.browser_site_allowlist = original_allowlist
    settings.browser_site_blocklist = original_blocklist
    reset_integration_timeout_rate_limit_state()


def test_browse_webpage_logs_blocked_runtime_audit(async_db):
    result = browse_webpage("http://localhost:3000/secret")

    assert "internal/private" in result.lower()

    async def _fetch():
        events = await audit_repository.list_events(limit=5)
        return [e for e in events if e["event_type"] == "integration_blocked"]

    events = asyncio.run(_fetch())
    assert events
    assert events[0]["tool_name"] == "browser:playwright"
    assert events[0]["details"]["hostname"] == "localhost"


def test_browse_webpage_logs_success_runtime_audit(async_db):
    with (
        patch("src.tools.browser_tool._browse", new=AsyncMock(return_value="hello from page")),
        patch("concurrent.futures.ThreadPoolExecutor", return_value=_ImmediateExecutor()),
    ):
        result = browse_webpage("https://example.com/docs")

    assert result == "hello from page"

    async def _fetch():
        events = await audit_repository.list_events(limit=5)
        return [e for e in events if e["event_type"] == "integration_succeeded"]

    events = asyncio.run(_fetch())
    assert events
    assert events[0]["tool_name"] == "browser:playwright"
    assert events[0]["details"]["hostname"] == "example.com"
    assert events[0]["details"]["action"] == "extract"


def test_browse_webpage_blocks_site_policy_domain(async_db):
    settings.browser_site_blocklist = "example.com"

    result = browse_webpage("https://docs.example.com/guide")

    assert "blocked by site policy" in result.lower()

    async def _fetch():
        events = await audit_repository.list_events(limit=5)
        return [e for e in events if e["event_type"] == "integration_blocked"]

    events = asyncio.run(_fetch())
    assert events
    assert events[0]["tool_name"] == "browser:playwright"
    assert events[0]["details"]["hostname"] == "docs.example.com"
    assert events[0]["details"]["site_policy_reason"] == "blocklisted_domain"
    assert events[0]["details"]["site_policy_rule"] == "example.com"


def test_browse_webpage_blocks_private_dns_resolution_preflight(async_db):
    with patch(
        "src.security.site_policy.socket.getaddrinfo",
        return_value=[(None, None, None, None, ("10.0.0.11", 0))],
    ):
        result = browse_webpage("https://public-looking.example/docs")

    assert "internal/private" in result.lower()

    async def _fetch():
        events = await audit_repository.list_events(limit=5)
        return [e for e in events if e["event_type"] == "integration_blocked"]

    events = asyncio.run(_fetch())
    assert events
    assert events[0]["details"]["site_policy_reason"] == "internal_private"
    assert events[0]["details"]["resolved_addresses"] == ["10.0.0.11"]


def test_browser_route_guard_blocks_internal_subrequest():
    route = AsyncMock()
    request = type("Request", (), {"url": "http://127.0.0.1/secret.js"})()

    asyncio.run(_route_guarded_browser_request(route, request))

    route.abort.assert_awaited_once()
    route.continue_.assert_not_called()


def test_browser_route_guard_allows_external_subrequest():
    route = AsyncMock()
    request = type("Request", (), {"url": "https://cdn.example.com/app.js"})()

    asyncio.run(_route_guarded_browser_request(route, request))

    route.continue_.assert_awaited_once()
    route.abort.assert_not_called()


def test_browse_webpage_logs_timeout_runtime_audit(async_db):
    with (
        patch("src.tools.browser_tool._browse", new=AsyncMock(side_effect=TimeoutError("Timed out"))),
        patch("concurrent.futures.ThreadPoolExecutor", return_value=_ImmediateExecutor()),
    ):
        result = browse_webpage("https://example.com/slow")

    assert "timed out after" in result.lower()

    async def _fetch():
        events = await audit_repository.list_events(limit=5)
        return [e for e in events if e["event_type"] == "integration_timed_out"]

    events = asyncio.run(_fetch())
    assert events
    assert events[0]["tool_name"] == "browser:playwright"
    assert events[0]["details"]["hostname"] == "example.com"
    assert events[0]["details"]["timeout_seconds"] == 30
    assert events[0]["details"]["timeout_rate_limited"] is True


def test_browse_webpage_redacts_private_url_from_failure(async_db):
    private_url = "https://user:password@example.com/private?token=secret#fragment"
    with (
        patch("src.tools.browser_tool._browse", new=AsyncMock(side_effect=RuntimeError("provider failed"))),
        patch("concurrent.futures.ThreadPoolExecutor", return_value=_ImmediateExecutor()),
    ):
        result = browse_webpage(private_url)

    assert result == "Error: browsing https://example.com/private?redacted failed."
    assert "password" not in result
    assert "secret" not in result
    assert "fragment" not in result

    async def _fetch():
        events = await audit_repository.list_events(limit=5)
        return [e for e in events if e["event_type"] == "integration_failed"]

    events = asyncio.run(_fetch())
    assert events
    assert events[0]["details"]["error"] == "browser_request_failed"


def test_browse_webpage_rate_limits_repeated_timeout_runtime_audit(async_db):
    with (
        patch("src.tools.browser_tool._browse", new=AsyncMock(side_effect=TimeoutError("Timed out"))),
        patch("concurrent.futures.ThreadPoolExecutor", return_value=_ImmediateExecutor()),
    ):
        first = browse_webpage("https://example.com/slow")
        second = browse_webpage("https://example.com/slow")

    assert "timed out after" in first.lower()
    assert "timed out after" in second.lower()

    async def _fetch():
        events = await audit_repository.list_events(limit=10)
        return [e for e in events if e["event_type"] == "integration_timed_out"]

    events = asyncio.run(_fetch())
    assert len(events) == 1
    assert events[0]["tool_name"] == "browser:playwright"
    assert events[0]["details"]["timeout_rate_limit_group"] == "browser:playwright:example.com:extract"
