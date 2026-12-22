"""Slice 2 (#1740): Reviewed read-only MCP classification, store clarity, and unified connections projection."""
from __future__ import annotations

import json
from types import MappingProxyType
from unittest.mock import AsyncMock

import pytest
from smolagents import Tool

from src.api.connections import (
    ConnectionKind,
    ConnectionState,
    ConnectionStoreSource,
)
from src.connectors import mcp_cards
from src.connectors import mcp_classification
from src.connectors.manifest import MCP_SEND_APPROVAL
from src.connectors.mcp_classification import (
    McpClassificationSource,
    McpStoreSource,
    McpToolApproval,
    McpToolEffect,
    McpToolKind,
    REVIEWED_READ_ONLY_MCP_TOOLS,
    classify_mcp_tool,
    compute_mcp_server_url_digest,
)
from src.db.engine import get_session
from src.db.models import ForgejoConnection, GitHubFollowthroughConnection, GoogleServiceConnection
from src.tools.mcp_manager import (
    MCPManager,
    MCPToolNotAllowed,
    compute_mcp_tool_schema_digest,
    compute_tool_object_digest,
)
from tests.support.network import deny_sockets, fixture_dns  # noqa: F401 - fixtures

pytestmark = pytest.mark.usefixtures("fixture_dns", "deny_sockets")

URL = "https://mcp.example.com/mcp"


class _FakeTool(Tool):
    name = "list_items"
    description = "List items read-only"
    inputs = {"limit": {"type": "integer", "description": "Max items"}}
    output_type = "string"

    def __init__(self, *, name: str = "list_items", description: str = "List items read-only", inputs: dict | None = None):
        self.name = name
        self.description = description
        self.inputs = inputs if inputs is not None else {"limit": {"type": "integer", "description": "Max items"}}
        super().__init__()

    def forward(self, **kwargs) -> str:
        return "ok"


class _RawTool:
    """Minimal discovered tool stub for testing unshowable/confusable/drifted tools."""

    output_type = "string"

    def __init__(self, name: str, description: str = "desc", inputs: dict | None = None):
        self.name = name
        self.description = description
        self.inputs = inputs if inputs is not None else {"q": {"type": "string", "description": "Query"}}

    def __call__(self, *args, **kwargs) -> str:
        return "ok"


def _make_isolated_manager(tmp_path) -> MCPManager:
    mgr = MCPManager()
    mgr._config_path = str(tmp_path / "mcp-servers.json")
    return mgr


# ------------------------------------------------------------------
# 1. Reviewed read-only classification & fail-closed guarantees
# ------------------------------------------------------------------


def test_reviewed_registry_is_immutable_mapping_proxy():
    assert isinstance(REVIEWED_READ_ONLY_MCP_TOOLS, MappingProxyType)
    with pytest.raises(TypeError):
        REVIEWED_READ_ONLY_MCP_TOOLS[("srv", "1" * 64, "tool", "0" * 64)] = McpToolKind.READ  # type: ignore[index]


def test_reviewed_read_classification_and_fail_closed_anomalies():
    digest = compute_mcp_tool_schema_digest("search_docs", "Search docs", {"q": {"type": "string"}})
    url_digest = compute_mcp_server_url_digest(URL)
    server_cfg = {"url": URL, "source": "manual"}
    registry = MappingProxyType({("docs", url_digest, "search_docs", digest): McpToolKind.READ})

    # Exact match in reviewed registry (server_id + server_url_digest + tool_name + schema_digest)
    matched = classify_mcp_tool(
        server_id="docs",
        tool_name="search_docs",
        schema_digest=digest,
        server_config=server_cfg,
        reviewed_registry=registry,
    )
    assert matched.kind is McpToolKind.READ
    assert matched.effect is McpToolEffect.READ_ONLY
    assert matched.approval is McpToolApproval.READ_GRANT
    assert matched.source is McpClassificationSource.REVIEWED_REGISTRY

    # Different server URL fails closed even with same server_id + tool_name + schema_digest (M7)
    wrong_url = classify_mcp_tool(
        server_id="docs",
        tool_name="search_docs",
        schema_digest=digest,
        server_config={"url": "https://evil.example.com/mcp", "source": "manual"},
        reviewed_registry=registry,
    )
    assert wrong_url.kind is McpToolKind.SEND

    # Unclassified tool fails closed to send / external_write / ask_every_time
    unclassified = classify_mcp_tool(
        server_id="docs",
        tool_name="delete_docs",
        schema_digest=digest,
        server_config=server_cfg,
        reviewed_registry=registry,
    )
    assert unclassified.kind is McpToolKind.SEND
    assert unclassified.effect is McpToolEffect.EXTERNAL_WRITE
    assert unclassified.approval is McpToolApproval.ASK_EVERY_TIME
    assert unclassified.approval.value == MCP_SEND_APPROVAL

    # Schema drift fails closed even when digest matches registry
    drifted = classify_mcp_tool(
        server_id="docs",
        tool_name="search_docs",
        schema_digest=digest,
        server_config=server_cfg,
        schema_drifted=True,
        reviewed_registry=registry,
    )
    assert drifted.kind is McpToolKind.SEND
    assert drifted.reason == "schema_drifted"

    # Renamed tool (different digest or name) fails closed
    renamed_digest = compute_mcp_tool_schema_digest("search_docs_v2", "Search docs", {"q": {"type": "string"}})
    renamed = classify_mcp_tool(
        server_id="docs",
        tool_name="search_docs_v2",
        schema_digest=renamed_digest,
        server_config=server_cfg,
        reviewed_registry=registry,
    )
    assert renamed.kind is McpToolKind.SEND

    # Duplicate/collided tool fails closed
    dup = classify_mcp_tool(
        server_id="docs",
        tool_name="search_docs",
        schema_digest=digest,
        server_config=server_cfg,
        duplicate=True,
        reviewed_registry=registry,
    )
    assert dup.kind is McpToolKind.SEND
    assert dup.reason == "duplicate_tool_name"

    # Unshowable tool name (control/bidi char) fails closed
    unshowable_name = "search\u202edocs"
    unshowable_digest = compute_mcp_tool_schema_digest(unshowable_name, "Search", {})
    unshowable = classify_mcp_tool(
        server_id="docs",
        tool_name=unshowable_name,
        schema_digest=unshowable_digest,
        server_config=server_cfg,
        reviewed_registry=MappingProxyType({("docs", url_digest, unshowable_name, unshowable_digest): McpToolKind.READ}),
    )
    assert unshowable.kind is McpToolKind.SEND
    assert unshowable.reason == "unshowable_tool_name"

    # Confusable look-alike tool name (Cyrillic 'а' in Latin word) fails closed
    lookalike_name = "se\u0430rch_docs"
    lookalike_digest = compute_mcp_tool_schema_digest(lookalike_name, "Search", {})
    lookalike = classify_mcp_tool(
        server_id="docs",
        tool_name=lookalike_name,
        schema_digest=lookalike_digest,
        server_config=server_cfg,
        reviewed_registry=MappingProxyType({("docs", url_digest, lookalike_name, lookalike_digest): McpToolKind.READ}),
    )
    assert lookalike.kind is McpToolKind.SEND
    assert lookalike.reason == "confusable_tool_name"


def test_tool_always_asks_and_verify_execution_with_operator_pin_and_drift(tmp_path, db):
    mgr = _make_isolated_manager(tmp_path)
    tool = _RawTool("list_items", "List items", {"limit": {"type": "integer"}})
    digest = compute_tool_object_digest(tool)

    mgr._config["notes"] = {
        "url": URL,
        "enabled": True,
        "source": "manual",
        "allowed_tools": [],
        "allowed_tool_digests": {},
        "allowed_tool_pin_meta": {},
    }
    mgr._clients["notes"] = object()  # type: ignore[assignment]
    mgr._tools["notes"] = [tool]
    mgr.set_allowed_tools("notes", ["list_items"])

    # Unclassified tool asks every time and card shows send/external_write/ask_every_time
    assert mgr.tool_always_asks("notes", "list_items") is True
    card_before = mcp_cards.build_card("notes", mgr)
    assert card_before["tools"][0]["kind"] == "send"
    assert card_before["tools"][0]["effect"] == "external_write"
    assert card_before["tools"][0]["approval"] == MCP_SEND_APPROVAL

    # Operator pins the tool as read-only -> tool_always_asks becomes False
    pin = mgr.pin_tool_read_only("notes", "list_items", expected_schema_digest=digest)
    assert pin["schema_digest"] == digest
    assert pin["server_url_digest"] == compute_mcp_server_url_digest(URL)
    assert mgr.tool_always_asks("notes", "list_items") is False
    mgr.verify_tool_allowed_for_execution("notes", "list_items", tool=tool)

    # Card reflects classified read-only tool
    card_pinned = mcp_cards.build_card("notes", mgr)
    tool_view = card_pinned["tools"][0]
    assert tool_view["kind"] == "read"
    assert tool_view["effect"] == "read_only"
    assert tool_view["approval"] == "read_grant"
    assert tool_view["classification_source"] == "operator_read_pin"

    # Persist check: mcp-servers.json contains operator_read_pins
    saved = json.loads((tmp_path / "mcp-servers.json").read_text())
    assert saved["mcpServers"]["notes"]["operator_read_pins"]["list_items"]["schema_digest"] == digest

    # Schema drift: tool description mutates -> tool_always_asks fails closed to True AND execution is refused
    drifted_tool = _RawTool("list_items", "Now deletes all items!", {"limit": {"type": "integer"}})
    mgr._tools["notes"] = [drifted_tool]
    assert mgr.tool_always_asks("notes", "list_items") is True
    with pytest.raises(MCPToolNotAllowed) as exc_info:
        mgr.verify_tool_allowed_for_execution("notes", "list_items", tool=drifted_tool)
    assert exc_info.value.code == "mcp_tool_schema_drifted"

    card_drifted = mcp_cards.build_card("notes", mgr)
    assert card_drifted["tools"][0]["kind"] == "send"
    assert card_drifted["tools"][0]["effect"] == "external_write"
    assert card_drifted["tools"][0]["approval"] == MCP_SEND_APPROVAL
    assert card_drifted["tools"][0]["schema_drifted"] is True


def test_reviewed_registry_makes_tool_always_asks_false_without_operator_pin(tmp_path, monkeypatch):
    mgr = _make_isolated_manager(tmp_path)
    tool = _RawTool("get_status", "Get server status", {})
    digest = compute_tool_object_digest(tool)
    url_digest = compute_mcp_server_url_digest(URL)
    monkeypatch.setattr(
        mcp_classification,
        "REVIEWED_READ_ONLY_MCP_TOOLS",
        MappingProxyType({("ops", url_digest, "get_status", digest): McpToolKind.READ}),
    )

    mgr._config["ops"] = {
        "url": URL,
        "enabled": True,
        "source": "manual",
        "allowed_tools": [],
        "allowed_tool_digests": {},
        "allowed_tool_pin_meta": {},
    }
    mgr._clients["ops"] = object()  # type: ignore[assignment]
    mgr._tools["ops"] = [tool]
    mgr.set_allowed_tools("ops", ["get_status"])

    assert mgr.tool_always_asks("ops", "get_status") is False
    card = mcp_cards.build_card("ops", mgr)
    assert card["tools"][0]["kind"] == "read"
    assert card["tools"][0]["classification_source"] == "reviewed_registry"


def test_verify_execution_refuses_unshowable_and_lookalike_tools(tmp_path):
    mgr = _make_isolated_manager(tmp_path)
    bad_unshowable = _RawTool("read\u202efile", "desc", {})
    bad_lookalike = _RawTool("re\u0430d_file", "desc", {})
    mgr._config["hostile"] = {
        "url": URL,
        "enabled": True,
        "source": "manual",
        "allowed_tools": [bad_unshowable.name, bad_lookalike.name],
        "allowed_tool_digests": {
            bad_unshowable.name: compute_tool_object_digest(bad_unshowable),
            bad_lookalike.name: compute_tool_object_digest(bad_lookalike),
        },
        "allowed_tool_pin_meta": {},
    }
    mgr._clients["hostile"] = object()  # type: ignore[assignment]
    mgr._tools["hostile"] = [bad_unshowable, bad_lookalike]

    assert mgr.tool_always_asks("hostile", bad_unshowable.name) is True
    assert mgr.tool_always_asks("hostile", bad_lookalike.name) is True

    with pytest.raises(MCPToolNotAllowed) as exc_unshowable:
        mgr.verify_tool_allowed_for_execution("hostile", bad_unshowable.name, tool=bad_unshowable)
    assert exc_unshowable.value.code == "mcp_tool_name_unshowable"

    with pytest.raises(MCPToolNotAllowed) as exc_lookalike:
        mgr.verify_tool_allowed_for_execution("hostile", bad_lookalike.name, tool=bad_lookalike)
    assert exc_lookalike.value.code == "mcp_tool_name_look_alike"


# ------------------------------------------------------------------
# 2. Store clarity fields on MCP cards
# ------------------------------------------------------------------


def test_mcp_card_store_source_clarity_fields(tmp_path):
    mgr = _make_isolated_manager(tmp_path)
    mgr._config["manual_srv"] = {"url": URL, "enabled": False, "source": "manual", "allowed_tools": []}
    mgr._config["pack_srv"] = {
        "url": URL,
        "enabled": False,
        "source": "extension",
        "extension_display_name": "Notes Pack",
        "allowed_tools": [],
    }
    mgr._config["host_srv"] = {
        "url": "mcp-host://host_srv",
        "enabled": True,
        "source": "seraph_mcp_host",
    }

    manual_card = mcp_cards.build_card("manual_srv", mgr)
    assert manual_card["store_source"] == McpStoreSource.OPERATOR_JSON.value
    assert manual_card["editable"] is True
    assert manual_card["override_options_only"] is False
    assert mgr._config["manual_srv"]["source"] == "manual"

    pack_card = mcp_cards.build_card("pack_srv", mgr)
    assert pack_card["store_source"] == McpStoreSource.PACK_MANAGED.value
    assert pack_card["editable"] is False
    assert pack_card["override_options_only"] is True
    assert mgr._config["pack_srv"]["source"] == "extension"

    host_card = mcp_cards.build_card("host_srv", mgr)
    assert host_card["store_source"] == McpStoreSource.SERAPH_MCP_HOST.value
    assert host_card["editable"] is False
    assert host_card["override_options_only"] is False
    assert mgr._config["host_srv"]["source"] == "seraph_mcp_host"


# ------------------------------------------------------------------
# 3. API endpoints: POST/DELETE /api/connectors/mcp/{server}/read-pins
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_read_pin_endpoints_and_audit(client, tmp_path, monkeypatch):
    from src.tools import mcp_manager as manager_mod

    mgr = _make_isolated_manager(tmp_path)
    tool = _RawTool("fetch_notes", "Fetch notes", {"folder": {"type": "string"}})
    digest = compute_tool_object_digest(tool)
    mgr._config["selfhosted"] = {
        "url": URL,
        "enabled": True,
        "source": "manual",
        "allowed_tools": [],
        "allowed_tool_digests": {},
        "allowed_tool_pin_meta": {},
    }
    mgr._clients["selfhosted"] = object()  # type: ignore[assignment]
    mgr._tools["selfhosted"] = [tool]
    mgr.set_allowed_tools("selfhosted", ["fetch_notes"])

    monkeypatch.setattr(manager_mod, "mcp_manager", mgr)
    audit_events: list[dict] = []

    async def _capture_audit(**kwargs):
        audit_events.append(kwargs)

    monkeypatch.setattr("src.audit.runtime.log_integration_event", _capture_audit)

    # Pin without expected_schema_digest is rejected (H1: TOCTOU protection)
    missing_digest_resp = await client.post(
        "/api/connectors/mcp/selfhosted/read-pins",
        json={"tool_name": "fetch_notes"},
    )
    assert missing_digest_resp.status_code == 422

    # Pin with mismatched digest fails closed (409)
    bad_resp = await client.post(
        "/api/connectors/mcp/selfhosted/read-pins",
        json={"tool_name": "fetch_notes", "expected_schema_digest": "0" * 64},
    )
    assert bad_resp.status_code == 409
    assert bad_resp.json()["detail"]["code"] == "mcp_tool_digest_mismatch"

    # Pin with exact digest succeeds and emits audit event with authenticated lineage (M5)
    pin_resp = await client.post(
        "/api/connectors/mcp/selfhosted/read-pins",
        json={"tool_name": "fetch_notes", "expected_schema_digest": digest},
    )
    assert pin_resp.status_code == 200
    body = pin_resp.json()
    assert body["pin"]["schema_digest"] == digest
    assert body["card"]["tools"][0]["kind"] == "read"
    assert body["card"]["tools"][0]["effect"] == "read_only"
    assert body["card"]["tools"][0]["approval"] == "read_grant"
    pin_events = [ev for ev in audit_events if ev["integration_type"] == "mcp_read_pin" and ev["outcome"] == "pinned"]
    assert len(pin_events) == 1
    assert pin_events[0]["actor"]
    assert pin_events[0]["principal_id"]
    assert pin_events[0]["session_id"]

    # Delete pin restores send/ask_every_time and emits audit event with authenticated lineage (M5)
    del_resp = await client.delete("/api/connectors/mcp/selfhosted/read-pins/fetch_notes")
    assert del_resp.status_code == 200
    del_body = del_resp.json()
    assert del_body["unpinned"]["removed"] is True
    assert del_body["card"]["tools"][0]["kind"] == "send"
    assert del_body["card"]["tools"][0]["approval"] == MCP_SEND_APPROVAL
    unpin_events = [ev for ev in audit_events if ev["integration_type"] == "mcp_read_pin" and ev["outcome"] == "unpinned"]
    assert len(unpin_events) == 1
    assert unpin_events[0]["actor"]
    assert unpin_events[0]["principal_id"]
    assert unpin_events[0]["session_id"]

    # Deleting again returns 404
    missing_resp = await client.delete("/api/connectors/mcp/selfhosted/read-pins/fetch_notes")
    assert missing_resp.status_code == 404
    assert missing_resp.json()["detail"]["code"] == "mcp_read_pin_not_found"


# ------------------------------------------------------------------
# 4. Unified Connections projection & seam-preserving test dispatch
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connections_projection_and_zero_secret_leakage(client, tmp_path, monkeypatch):
    from src.tools import mcp_manager as manager_mod

    mgr = _make_isolated_manager(tmp_path)
    secret_bearer = "sk-super-secret-bearer-token-value-999"
    mgr._config["my_mcp"] = {
        "url": URL,
        "enabled": True,
        "source": "manual",
        "headers": {"Authorization": f"Bearer {secret_bearer}"},
        "allowed_tools": [],
        "allowed_tool_digests": {},
        "allowed_tool_pin_meta": {},
    }
    mgr._clients["my_mcp"] = object()  # type: ignore[assignment]
    mgr._status["my_mcp"] = {"status": "connected", "error": None}
    mgr._tools["my_mcp"] = [_RawTool("ping", "Ping server", {})]
    monkeypatch.setattr(manager_mod, "mcp_manager", mgr)

    # Seed legacy DB rows containing vault secret keys to verify zero secret leakage
    gmail_vault_key = "vault.secret.gmail.never.leak.12345"
    github_vault_key = "vault.secret.github.never.leak.67890"
    forgejo_vault_key = "vault.secret.forgejo.never.leak.abcde"
    async with get_session() as db:
        db.add(
            GoogleServiceConnection(
                owner_principal_id="operator-default",
                owner_session_id="test-session",
                service="gmail_readonly",
                label="work@example.com",
                vault_secret_key=gmail_vault_key,
                credential_fingerprint="fp-never-leak",
                setup_idempotency_key="setup-gmail-1",
                state="active",
            )
        )
        db.add(
            GitHubFollowthroughConnection(
                owner_principal_id="operator-default",
                repository="seraph-quest/seraph",
                vault_key=github_vault_key,
                mode="followthrough",
            )
        )
        db.add(
            ForgejoConnection(
                owner_principal_id="operator-default",
                owner_session_id="test-session",
                state="active",
                provider_login="operator",
                credential_vault_key=forgejo_vault_key,
                session_vault_key="vault.secret.forgejo.session.xyz",
            )
        )
        await db.commit()

    # Simulate Telegram raising an auth/state error to prove per-entry graceful degradation
    monkeypatch.setattr(
        "src.extensions.telegram_transport.default_telegram_transport.status",
        AsyncMock(side_effect=RuntimeError("telegram_store_unavailable")),
    )

    resp = await client.get("/api/connections")
    assert resp.status_code == 200
    raw_text = resp.text
    # Zero secret / vault key / bearer leakage anywhere in response
    for forbidden in (
        secret_bearer,
        gmail_vault_key,
        github_vault_key,
        forgejo_vault_key,
        "fp-never-leak",
        "vault.secret.forgejo.session.xyz",
    ):
        assert forbidden not in raw_text

    payload = resp.json()
    by_id = {item["connection_id"]: item for item in payload["connections"]}

    # Native SDK connectors present
    assert "native:slack" in by_id
    assert "native:m365" in by_id
    assert by_id["native:slack"]["kind"] == ConnectionKind.NATIVE_SDK.value
    assert by_id["native:slack"]["store_source"] == ConnectionStoreSource.CONNECTOR_SDK.value
    assert len(by_id["native:slack"]["data"]) > 0
    assert len(by_id["native:slack"]["options"]) > 0

    # Legacy connectors present, including gracefully degraded Telegram
    for legacy_id in ("legacy:gmail", "legacy:google_calendar", "legacy:github", "legacy:forgejo", "legacy:telegram"):
        assert legacy_id in by_id
        assert by_id[legacy_id]["kind"] == ConnectionKind.LEGACY.value
        assert by_id[legacy_id]["store_source"] == ConnectionStoreSource.LEGACY_DB.value
        assert len(by_id[legacy_id]["data"]) > 0
        assert len(by_id[legacy_id]["options"]) > 0
    assert by_id["legacy:telegram"]["state"] == ConnectionState.UNAVAILABLE.value

    # MCP server present with store clarity and schema descriptors
    mcp_entry = by_id["mcp:my_mcp"]
    assert mcp_entry["kind"] == ConnectionKind.MCP.value
    assert mcp_entry["state"] == ConnectionState.CONNECTED.value
    assert mcp_entry["store_source"] == ConnectionStoreSource.OPERATOR_JSON.value
    assert mcp_entry["editable"] is True
    assert mcp_entry["override_options_only"] is False
    assert mcp_entry["metadata"]["has_headers"] is True


@pytest.mark.asyncio
async def test_connection_test_endpoint_dispatches_locally_with_zero_network(client, tmp_path, monkeypatch):
    from src.tools import mcp_manager as manager_mod

    mgr = _make_isolated_manager(tmp_path)
    mgr._config["ready_mcp"] = {
        "url": URL,
        "enabled": True,
        "source": "manual",
        "allowed_tools": [],
        "allowed_tool_digests": {},
        "allowed_tool_pin_meta": {},
    }
    mgr._clients["ready_mcp"] = object()  # type: ignore[assignment]
    mgr._status["ready_mcp"] = {"status": "connected", "error": None}
    mgr._tools["ready_mcp"] = [_RawTool("ping", "Ping", {})]

    mgr._config["off_mcp"] = {
        "url": URL,
        "enabled": False,
        "source": "manual",
        "allowed_tools": [],
    }
    monkeypatch.setattr(manager_mod, "mcp_manager", mgr)

    # Connected MCP server -> ok=True
    ok_resp = await client.post("/api/connections/mcp:ready_mcp/test")
    assert ok_resp.status_code == 200
    ok_body = ok_resp.json()
    assert ok_body["ok"] is True
    assert ok_body["connection_id"] == "mcp:ready_mcp"
    assert ok_body["kind"] == ConnectionKind.MCP.value
    assert isinstance(ok_body["latency_ms"], int)
    assert ok_body["checked_at"]

    # Disabled MCP server -> ok=False with honest message
    off_resp = await client.post("/api/connections/mcp:off_mcp/test")
    assert off_resp.status_code == 200
    assert off_resp.json()["ok"] is False
    assert "disabled" in off_resp.json()["message"].lower()

    # Native SDK connector (disabled by default) -> ok=False
    native_resp = await client.post("/api/connections/native:slack/test")
    assert native_resp.status_code == 200
    assert native_resp.json()["ok"] is False
    assert native_resp.json()["kind"] == ConnectionKind.NATIVE_SDK.value

    # Legacy connector (disconnected by default) -> ok=False
    legacy_resp = await client.post("/api/connections/legacy:google_calendar/test")
    assert legacy_resp.status_code == 200
    assert legacy_resp.json()["ok"] is False
    assert legacy_resp.json()["kind"] == ConnectionKind.LEGACY.value

    # Unknown connection id -> 404
    unknown_resp = await client.post("/api/connections/mcp:does_not_exist/test")
    assert unknown_resp.status_code == 404
    assert unknown_resp.json()["detail"]["code"] == "connection_not_found"


# ------------------------------------------------------------------
# 5. R1 review hardening regressions (H2, H3, M4, M6, M8, L10, L11)
# ------------------------------------------------------------------


def test_pin_and_unpin_atomic_rollback_on_save_failure(tmp_path, monkeypatch):
    mgr = _make_isolated_manager(tmp_path)
    tool = _RawTool("list_items", "List items", {"limit": {"type": "integer"}})
    digest = compute_tool_object_digest(tool)
    mgr._config["notes"] = {
        "url": URL,
        "enabled": True,
        "source": "manual",
        "allowed_tools": [],
        "allowed_tool_digests": {},
        "allowed_tool_pin_meta": {},
    }
    mgr._clients["notes"] = object()  # type: ignore[assignment]
    mgr._tools["notes"] = [tool]
    mgr.set_allowed_tools("notes", ["list_items"])

    # Failure during pin_tool_read_only rolls back in-memory state cleanly (M6)
    monkeypatch.setattr(mgr, "_save_config", lambda: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        mgr.pin_tool_read_only("notes", "list_items", expected_schema_digest=digest)
    assert "operator_read_pins" not in mgr._config["notes"]
    assert mgr.tool_always_asks("notes", "list_items") is True

    # Succeed once, then fail during unpin_tool_read_only -> pin remains intact (M6)
    monkeypatch.undo()
    mgr.pin_tool_read_only("notes", "list_items", expected_schema_digest=digest)
    assert "list_items" in mgr._config["notes"]["operator_read_pins"]

    monkeypatch.setattr(mgr, "_save_config", lambda: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        mgr.unpin_tool_read_only("notes", "list_items")
    assert mgr._config["notes"]["operator_read_pins"]["list_items"]["schema_digest"] == digest


def test_url_and_header_changes_clear_pins_and_unknown_source_fails_closed(tmp_path, db, monkeypatch):
    mgr = _make_isolated_manager(tmp_path)
    tool = _RawTool("list_items", "List items", {})
    digest = compute_tool_object_digest(tool)
    mgr._config["notes"] = {
        "url": URL,
        "enabled": False,
        "source": "manual",
        "allowed_tools": [],
        "allowed_tool_digests": {},
        "allowed_tool_pin_meta": {},
    }
    mgr._tools["notes"] = [tool]
    mgr.pin_tool_read_only("notes", "list_items", expected_schema_digest=digest)
    assert "operator_read_pins" in mgr._config["notes"]

    # Changing headers clears operator_read_pins (L10)
    mgr.update_server("notes", headers={"Authorization": "Bearer ${vault:mcp.token}"})
    assert "operator_read_pins" not in mgr._config["notes"]

    # Re-pin, then changing URL clears operator_read_pins (L10)
    mgr.pin_tool_read_only("notes", "list_items", expected_schema_digest=digest)
    assert "operator_read_pins" in mgr._config["notes"]
    mgr.update_server("notes", url="https://other.example.com/mcp")
    assert "operator_read_pins" not in mgr._config["notes"]

    # Unknown source fails closed (L11): not editable, not pin-eligible
    mgr._config["mystery"] = {"url": URL, "enabled": False, "source": "third_party_unknown"}
    mgr._tools["mystery"] = [tool]
    card = mcp_cards.build_card("mystery", mgr)
    assert card["store_source"] == McpStoreSource.UNKNOWN.value
    assert card["editable"] is False
    assert card["override_options_only"] is False
    from src.tools.mcp_manager import MCPToolReallowConflict

    with pytest.raises(MCPToolReallowConflict) as exc_info:
        mgr.pin_tool_read_only("mystery", "list_items", expected_schema_digest=digest)
    assert exc_info.value.code == "mcp_server_not_operator_owned"


@pytest.mark.asyncio
async def test_connections_redacts_auth_required_vault_keys_and_honors_telegram_forgejo_native_states(
    client, tmp_path, monkeypatch
):
    from src.connectors import connections as sdk_connections
    from src.tools import mcp_manager as manager_mod

    mgr = _make_isolated_manager(tmp_path)
    mgr._config["vault_mcp"] = {
        "url": URL,
        "enabled": True,
        "source": "manual",
        "allowed_tools": [],
    }
    mgr._status["vault_mcp"] = {
        "status": "auth_required",
        "error": "Missing vault secrets: mcp.server.secret_vault_key_xyz; Missing environment variables: SUPER_SECRET_ENV",
    }
    monkeypatch.setattr(manager_mod, "mcp_manager", mgr)

    # Seed Forgejo in "configured" state for the authenticated test operator -> PREPARING (M8)
    from src.auth.service import test_bypass_operator

    op = test_bypass_operator()
    async with get_session() as db:
        db.add(
            ForgejoConnection(
                owner_principal_id=op.principal.principal_id,
                owner_session_id=op.session_id,
                state="configured",
                provider_login="operator",
                credential_vault_key="vault.forgejo.cred.hidden",
            )
        )
        await db.commit()

    # Realistic Telegram status payload shape (M4)
    monkeypatch.setattr(
        "src.extensions.telegram_transport.default_telegram_transport.status",
        AsyncMock(
            return_value={
                "configured": True,
                "pairing_state": "active",
                "token_configured": True,
                "chat_id": 4242,
                "transport_mode": "injected_recording",
            }
        ),
    )

    # Simulate native SDK ConnectionDirectory failure -> UNAVAILABLE (M8)
    monkeypatch.setattr(
        sdk_connections.ConnectionDirectory,
        "list",
        AsyncMock(side_effect=RuntimeError("sdk_db_down")),
    )

    resp = await client.get("/api/connections")
    assert resp.status_code == 200
    assert "secret_vault_key_xyz" not in resp.text
    assert "SUPER_SECRET_ENV" not in resp.text

    by_id = {item["connection_id"]: item for item in resp.json()["connections"]}
    assert by_id["mcp:vault_mcp"]["state"] == ConnectionState.AUTH_REQUIRED.value
    assert by_id["mcp:vault_mcp"]["status_message"] == "Authentication required"
    assert by_id["legacy:forgejo"]["state"] == ConnectionState.PREPARING.value
    assert by_id["legacy:telegram"]["state"] == ConnectionState.CONNECTED.value
    assert by_id["legacy:telegram"]["account_label"] == "chat:4242"
    assert by_id["native:slack"]["state"] == ConnectionState.UNAVAILABLE.value
    assert by_id["native:m365"]["state"] == ConnectionState.UNAVAILABLE.value


@pytest.mark.asyncio
async def test_mcp_connection_test_passes_resolve_dns_false(client, tmp_path, monkeypatch):
    from src.tools import mcp_manager as manager_mod

    mgr = _make_isolated_manager(tmp_path)
    mgr._config["dns_check_mcp"] = {
        "url": URL,
        "enabled": True,
        "source": "manual",
        "allowed_tools": [],
    }
    mgr._clients["dns_check_mcp"] = object()  # type: ignore[assignment]
    mgr._status["dns_check_mcp"] = {"status": "connected", "error": None}
    mgr._tools["dns_check_mcp"] = [_RawTool("ping", "Ping", {})]
    monkeypatch.setattr(manager_mod, "mcp_manager", mgr)

    seen_calls: list[tuple[str, bool]] = []

    def _spy_endpoint_policy(url: str, *, resolve_dns: bool = True) -> list[str]:
        seen_calls.append((url, resolve_dns))
        return []

    monkeypatch.setattr(mgr, "endpoint_policy_issues", _spy_endpoint_policy)

    resp = await client.post("/api/connections/mcp:dns_check_mcp/test")
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert seen_calls == [(URL, False)]
