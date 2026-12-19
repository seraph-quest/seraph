"""Tests for MCP API endpoints (src/api/mcp.py)."""

from dataclasses import replace
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
import pytest
from starlette.requests import Request

from src.approval.runtime import get_current_session_id, get_current_trust_principal
from src.audit.repository import audit_repository
from src.auth.service import test_bypass_operator as _test_bypass_operator
from src.security.trust_contract import PrincipalType
from tests.support.network import deny_sockets, fixture_dns  # noqa: F401 - fixtures

# The endpoint validator resolves DNS through the site policy; fixture_dns
# answers with a public address so no result depends on the runner (#1496).
pytestmark = pytest.mark.usefixtures("fixture_dns")


def _mcp_request(operator) -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/mcp/servers",
            "headers": [],
            "query_string": b"",
            "state": {"operator": operator},
        }
    )


def _invalid_mcp_operators(operator):
    return (
        None,
        replace(operator, principal=replace(operator.principal, revoked=True)),
        replace(operator, principal=replace(operator.principal, session_id="other-session")),
        replace(operator, principal=replace(operator.principal, principal_type=PrincipalType.SERVICE)),
        replace(operator, principal=replace(operator.principal, grants=())),
    )


@pytest.mark.asyncio
async def test_validate_server_returns_missing_env_var_warnings(client):
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr.inspect_headers.return_value = (["API_TOKEN"], [], ["env"])
        mock_mgr._config = {}

        resp = await client.post(
            "/api/mcp/servers/validate",
            json={
                "name": "http-request",
                "url": "https://example.com/mcp",
                "headers": {"Authorization": "Bearer ${API_TOKEN}"},
                "enabled": True,
                "description": "HTTP tools",
                "auth_hint": "Set API_TOKEN",
            },
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["valid"] is True
    assert data["status"] == "auth_required"
    assert data["missing_env_vars"] == ["API_TOKEN"]
    assert data["warnings"]
    assert data["existing"] is False


@pytest.mark.asyncio
async def test_validate_server_rejects_invalid_url(client):
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr.inspect_headers.return_value = ([], [], [])
        mock_mgr._config = {"gh": {"url": "https://api.github.com/mcp"}}

        resp = await client.post(
            "/api/mcp/servers/validate",
            json={"name": "gh", "url": "ftp://bad", "enabled": True},
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["valid"] is False
    assert data["status"] == "invalid"
    assert "Server URL must use http or https" in data["issues"]
    assert data["existing"] is True


@pytest.mark.asyncio
async def test_validate_server_rejects_raw_sensitive_header(client):
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr.inspect_headers.return_value = ([], [], ["inline"])
        mock_mgr._config = {}

        resp = await client.post(
            "/api/mcp/servers/validate",
            json={
                "name": "gh",
                "url": "https://example.com/mcp",
                "headers": {"Authorization": "Bearer raw-token"},
                "enabled": True,
            },
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["valid"] is False
    assert data["status"] == "invalid"
    assert "Sensitive header 'Authorization'" in data["issues"][0]


@pytest.mark.asyncio
async def test_validate_server_rejects_private_network_endpoint(client):
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr.inspect_headers.return_value = ([], [], [])
        mock_mgr._config = {}

        resp = await client.post(
            "/api/mcp/servers/validate",
            json={
                "name": "local",
                "url": "http://127.0.0.1:8765/mcp",
                "enabled": True,
            },
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["valid"] is False
    assert data["status"] == "invalid"
    assert "blocked by site policy: internal_private" in data["issues"][0]


@pytest.mark.asyncio
async def test_validate_server_rejects_mixed_raw_and_placeholder_sensitive_header(client):
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr.inspect_headers.return_value = ([], [], ["env"])
        mock_mgr._config = {}

        resp = await client.post(
            "/api/mcp/servers/validate",
            json={
                "name": "gh",
                "url": "https://example.com/mcp",
                "headers": {"Authorization": "Bearer raw-token${DUMMY}"},
                "enabled": True,
            },
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["valid"] is False
    assert data["status"] == "invalid"
    assert "Sensitive header 'Authorization'" in data["issues"][0]


@pytest.mark.asyncio
async def test_validate_server_degrades_when_credential_inspection_fails(client):
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr.inspect_headers.side_effect = RuntimeError("vault unavailable")
        mock_mgr._config = {}

        resp = await client.post(
            "/api/mcp/servers/validate",
            json={
                "name": "gh",
                "url": "https://example.com/mcp",
                "headers": {"Authorization": "Bearer ${vault:mcp.server.gh.bearer_token}"},
                "enabled": True,
            },
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["valid"] is False
    assert data["status"] == "invalid"
    assert "Credential inspection failed: vault unavailable" in data["issues"]


@pytest.mark.asyncio
async def test_add_server_denies_invalid_operator_before_manager_mutation():
    from src.api.mcp import AddServerRequest, add_server

    operator = _test_bypass_operator()
    request_body = AddServerRequest(name="gh", url="https://example.com/mcp")
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr._config = {}
        for invalid_operator in _invalid_mcp_operators(operator):
            with pytest.raises(HTTPException) as raised:
                await add_server(request_body, _mcp_request(invalid_operator))
            assert raised.value.status_code == 401
            assert raised.value.detail == {"code": "authentication_required"}

        mock_mgr.add_server.assert_not_called()


@pytest.mark.asyncio
async def test_add_server_binds_operator_and_resets_context_on_success_and_failure():
    from src.api.mcp import AddServerRequest, add_server

    operator = _test_bypass_operator()
    request = _mcp_request(operator)
    request_body = AddServerRequest(name="gh", url="https://example.com/mcp")
    before_session = get_current_session_id()
    before_principal = get_current_trust_principal()
    observed: list[object] = []

    def observe_add(**_kwargs):
        observed.append(get_current_trust_principal())

    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr._config = {}
        mock_mgr.add_server.side_effect = observe_add
        response = await add_server(request_body, request)

        assert response == {"status": "created", "name": "gh"}
        assert observed[-1] is not None
        assert observed[-1].principal_id == operator.principal.principal_id
        assert observed[-1].principal_type is PrincipalType.OPERATOR
        assert observed[-1].session_id == operator.session_id
        assert get_current_session_id() == before_session
        assert get_current_trust_principal() == before_principal

        mock_mgr.add_server.side_effect = RuntimeError("manager unavailable")
        with pytest.raises(RuntimeError, match="manager unavailable"):
            await add_server(request_body, request)

    assert observed[-1] is not None
    assert observed[-1].session_id == operator.session_id
    assert get_current_session_id() == before_session
    assert get_current_trust_principal() == before_principal


@pytest.mark.asyncio
async def test_test_server_denies_invalid_operator_before_credentials_or_external_dispatch():
    from src.api.mcp import test_server

    operator = _test_bypass_operator()
    with (
        patch("src.api.mcp.mcp_manager") as mock_mgr,
        patch("src.api.mcp.ManagedMCPClient") as mock_client,
    ):
        mock_mgr._config = {
            "gh": {
                "url": "https://example.com/mcp",
                "headers": {"Authorization": "Bearer ${GITHUB_TOKEN}"},
            }
        }
        for invalid_operator in _invalid_mcp_operators(operator):
            with pytest.raises(HTTPException) as raised:
                await test_server("gh", _mcp_request(invalid_operator))
            assert raised.value.status_code == 401
            assert raised.value.detail == {"code": "authentication_required"}

        mock_mgr.resolve_headers.assert_not_called()
        mock_client.assert_not_called()


@pytest.mark.asyncio
async def test_set_token_happy_path(client):
    """POST /api/mcp/servers/{name}/token should set token and return updated entry."""
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr.set_token.return_value = True
        mock_mgr.get_config.return_value = [
            {
                "name": "gh",
                "url": "http://gh/mcp",
                "enabled": True,
                "connected": True,
                "tool_count": 5,
                "description": "GitHub",
                "status": "connected",
                "status_message": None,
                "has_headers": True,
                "auth_hint": "",
            }
        ]

        resp = await client.post(
            "/api/mcp/servers/gh/token",
            json={"token": "ghp_abc123"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "updated"
        assert data["server"]["name"] == "gh"
        assert data["server"]["status"] == "connected"
        mock_mgr.set_token.assert_called_once_with("gh", "ghp_abc123")


@pytest.mark.asyncio
async def test_set_token_unknown_server(client):
    """POST /api/mcp/servers/{name}/token should return 404 for unknown server."""
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr.set_token.return_value = False

        resp = await client.post(
            "/api/mcp/servers/nonexistent/token",
            json={"token": "tok"},
        )
        assert resp.status_code == 404


@pytest.mark.asyncio
async def test_set_token_rejects_extension_managed_entry(client):
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr._config = {
            "github-packaged": {
                "url": "https://example.test/mcp",
                "source": "extension",
                "extension_id": "seraph.test-connector",
                "extension_display_name": "Test Connector",
            }
        }

        resp = await client.post(
            "/api/mcp/servers/github-packaged/token",
            json={"token": "secret"},
        )

    assert resp.status_code == 409
    assert "token updates" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_update_server_rejects_extension_managed_entry(client):
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr._config = {
            "github-packaged": {
                "url": "https://example.test/mcp",
                "source": "extension",
                "extension_id": "seraph.test-connector",
                "extension_display_name": "Test Connector",
            }
        }

        resp = await client.put("/api/mcp/servers/github-packaged", json={"enabled": False})

    assert resp.status_code == 409
    assert "managed by Test Connector" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_add_server_rejects_raw_sensitive_header(client):
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr._config = {}

        resp = await client.post(
            "/api/mcp/servers",
            json={
                "name": "gh",
                "url": "https://example.com/mcp",
                "headers": {"Authorization": "Bearer raw-token"},
                "enabled": True,
            },
        )

    assert resp.status_code == 400
    assert "Sensitive header 'Authorization'" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_add_server_rejects_private_network_endpoint(client):
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr._config = {}

        resp = await client.post(
            "/api/mcp/servers",
            json={
                "name": "local",
                "url": "http://169.254.169.254/latest/meta-data",
                "enabled": True,
            },
        )

    assert resp.status_code == 400
    assert "blocked by site policy: internal_private" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_add_server_rejects_mixed_raw_and_placeholder_sensitive_header(client):
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr._config = {}

        resp = await client.post(
            "/api/mcp/servers",
            json={
                "name": "gh",
                "url": "https://example.com/mcp",
                "headers": {"Authorization": "Bearer raw-token${DUMMY}"},
                "enabled": True,
            },
        )

    assert resp.status_code == 400
    assert "Sensitive header 'Authorization'" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_update_server_rejects_mixed_raw_and_placeholder_sensitive_header(client):
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr._config = {"gh": {"url": "https://example.com/mcp", "headers": {}}}

        resp = await client.put(
            "/api/mcp/servers/gh",
            json={
                "headers": {"Authorization": "Bearer raw-token${DUMMY}"},
            },
        )

    assert resp.status_code == 400
    assert "Sensitive header 'Authorization'" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_update_server_rejects_private_network_endpoint(client):
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr._config = {"gh": {"url": "https://example.com/mcp", "headers": {}}}

        resp = await client.put(
            "/api/mcp/servers/gh",
            json={"url": "http://localhost:9000/mcp"},
        )

    assert resp.status_code == 400
    assert "blocked by site policy: internal_private" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_remove_server_rejects_extension_managed_entry(client):
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr._config = {
            "github-packaged": {
                "url": "https://example.test/mcp",
                "source": "extension",
                "extension_id": "seraph.test-connector",
                "extension_display_name": "Test Connector",
            }
        }

        resp = await client.delete("/api/mcp/servers/github-packaged")

    assert resp.status_code == 409
    assert "extension connector lifecycle" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_test_server_rejects_extension_managed_entry(client):
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr._config = {
            "github-packaged": {
                "url": "https://example.test/mcp",
                "source": "extension",
                "extension_id": "seraph.test-connector",
                "extension_display_name": "Test Connector",
            }
        }

        resp = await client.post("/api/mcp/servers/github-packaged/test")

    assert resp.status_code == 409
    assert "raw MCP tests" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_test_server_auth_required_for_missing_vars(client):
    """POST /api/mcp/servers/{name}/test should return auth_required for unresolved env vars."""
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr._config = {
            "gh": {
                "url": "http://gh/mcp",
                "headers": {"Authorization": "Bearer ${GITHUB_TOKEN}"},
            }
        }
        mock_mgr.resolve_headers.return_value = (
            {"Authorization": "Bearer ${GITHUB_TOKEN}"},
            ["GITHUB_TOKEN"],
            [],
            ["env"],
        )

        resp = await client.post("/api/mcp/servers/gh/test")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "auth_required"
        assert "GITHUB_TOKEN" in data["missing_env_vars"]


@pytest.mark.asyncio
async def test_test_server_rejects_private_network_endpoint(async_db, client):
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr._config = {
            "local": {
                "url": "http://127.0.0.1:8765/mcp",
                "headers": None,
            }
        }

        resp = await client.post("/api/mcp/servers/local/test")

    assert resp.status_code == 400
    assert "blocked by site policy: internal_private" in resp.json()["detail"]

    events = await audit_repository.list_events(limit=10)
    assert any(
        event["event_type"] == "integration_blocked"
        and event["tool_name"] == "mcp_test:local"
        and event["details"]["status"] == "site_policy_blocked"
        for event in events
    )


@pytest.mark.asyncio
async def test_test_server_auth_required_logs_runtime_audit(async_db, client):
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr._config = {
            "gh": {
                "url": "http://gh/mcp",
                "headers": {"Authorization": "Bearer ${GITHUB_TOKEN}"},
            }
        }
        mock_mgr.resolve_headers.return_value = (
            {"Authorization": "Bearer ${GITHUB_TOKEN}"},
            ["GITHUB_TOKEN"],
            [],
            ["env"],
        )

        resp = await client.post("/api/mcp/servers/gh/test")
        assert resp.status_code == 200

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "integration_auth_required"
            and event["tool_name"] == "mcp_test:gh"
            and event["details"]["missing_env_vars"] == ["GITHUB_TOKEN"]
            for event in events
        )


@pytest.mark.asyncio
async def test_test_server_success_logs_runtime_audit(async_db, client):
    mock_tool = MagicMock(name="list_prs")
    mock_tool.name = "list_prs"
    mock_client = MagicMock()
    mock_client.get_tools.return_value = [mock_tool]

    with (
        patch("src.api.mcp.mcp_manager") as mock_mgr,
        patch("src.api.mcp.ManagedMCPClient", return_value=mock_client),
    ):
        mock_mgr._config = {
            "gh": {
                "url": "http://gh/mcp",
                "headers": {"Authorization": "Bearer ${GITHUB_TOKEN}"},
            }
        }
        mock_mgr.resolve_headers.return_value = (
            {"Authorization": "Bearer ghp_test"},
            [],
            [],
            ["env"],
        )

        resp = await client.post("/api/mcp/servers/gh/test")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["tool_count"] == 1
        assert data["tools"] == ["list_prs"]
        mock_client.disconnect.assert_called_once()

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "integration_succeeded"
            and event["tool_name"] == "mcp_test:gh"
            and event["details"]["tool_count"] == 1
            and event["details"]["tool_names"] == ["list_prs"]
            for event in events
        )


@pytest.mark.asyncio
async def test_test_server_auth_failed_logs_runtime_audit(async_db, client):
    with (
        patch("src.api.mcp.mcp_manager") as mock_mgr,
        patch("src.api.mcp.ManagedMCPClient", side_effect=Exception("HTTP 401 Unauthorized")),
    ):
        mock_mgr._config = {
            "gh": {
                "url": "http://gh/mcp",
                "headers": None,
            }
        }
        mock_mgr.resolve_headers.return_value = (None, [], [], [])

        resp = await client.post("/api/mcp/servers/gh/test")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "auth_failed"

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "integration_failed"
            and event["tool_name"] == "mcp_test:gh"
            and event["details"]["status"] == "auth_failed"
            for event in events
        )


@pytest.mark.asyncio
async def test_test_server_connection_failure_logs_runtime_audit(async_db, client):
    with (
        patch("src.api.mcp.mcp_manager") as mock_mgr,
        patch("src.api.mcp.ManagedMCPClient", side_effect=ConnectionError("refused")),
    ):
        mock_mgr._config = {
            "gh": {
                "url": "http://gh/mcp",
                "headers": None,
            }
        }
        mock_mgr.resolve_headers.return_value = (None, [], [], [])

        resp = await client.post("/api/mcp/servers/gh/test")
        assert resp.status_code == 502

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "integration_failed"
            and event["tool_name"] == "mcp_test:gh"
            and event["details"]["status"] == "connection_failed"
            and event["details"]["error"] == "refused"
            for event in events
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "status_code", "status"), [
    (ConnectionError("tools listing refused"), 502, "connection_failed"),
    (RuntimeError("HTTP 401 Unauthorized"), 200, "auth_failed"),
])
async def test_test_server_disconnects_a_client_whose_probe_failed_after_connecting(
        async_db, client, error, status_code, status):
    """#1026: a probe that connected and then failed closes its client, as the extension connector test does."""
    mock_client = MagicMock()
    mock_client.get_tools.side_effect = error
    mock_client.disconnect.side_effect = RuntimeError("disconnect failed too")
    with (
        patch("src.api.mcp.mcp_manager") as mock_mgr,
        patch("src.api.mcp.ManagedMCPClient", return_value=mock_client),
    ):
        mock_mgr._config = {"gh": {"url": "http://gh/mcp", "headers": None}}
        mock_mgr.resolve_headers.return_value = (None, [], [], [])

        resp = await client.post("/api/mcp/servers/gh/test")

    mock_client.disconnect.assert_called_once_with()
    # The disconnect failure never replaces the probe's own result.
    assert resp.status_code == status_code
    if status_code == 200:
        assert resp.json()["status"] == status
    events = await audit_repository.list_events(limit=10)
    assert any(event["event_type"] == "integration_failed" and event["tool_name"] == "mcp_test:gh"
               and event["details"]["status"] == status for event in events)


@pytest.mark.asyncio
async def test_test_server_credential_resolution_failure_degrades_to_auth_required(async_db, client):
    with patch("src.api.mcp.mcp_manager") as mock_mgr:
        mock_mgr._config = {
            "gh": {
                "url": "http://gh/mcp",
                "headers": {"Authorization": "Bearer ${vault:mcp.server.gh.bearer_token}"},
            }
        }
        mock_mgr.resolve_headers.side_effect = RuntimeError("vault unavailable")

        resp = await client.post("/api/mcp/servers/gh/test")

    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "auth_required"
    assert data["message"] == "Credential resolution failed: vault unavailable"

    events = await audit_repository.list_events(limit=10)
    assert any(
        event["event_type"] == "integration_auth_required"
        and event["tool_name"] == "mcp_test:gh"
        and event["details"]["status"] == "credential_resolution_failed"
        and event["details"]["error"] == "vault unavailable"
        for event in events
    )
