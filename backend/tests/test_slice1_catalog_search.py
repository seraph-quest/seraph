"""Focused tests for Slice 1 (#1739): unified catalog search and connector field schema."""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from src.api.catalog_search import CatalogSearchKind
from src.extensions.connectors import (
    ConnectorDefinitionError,
    ConnectorFieldGroup,
    parse_managed_connector_definition,
)
from src.tools.mcp_manager import mcp_manager


@pytest.mark.asyncio
async def test_catalog_search_returns_all_kinds_and_filters(client: AsyncClient) -> None:
    resp = await client.get("/api/catalog/search")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["query"] == ""
    assert payload["total"] >= len(payload["items"]) > 0
    kinds = {item["kind"] for item in payload["items"]}
    assert CatalogSearchKind.CONNECTION.value in kinds
    assert CatalogSearchKind.SETTING.value in kinds
    assert CatalogSearchKind.ROUTINE.value in kinds

    # Filter by kind=setting and query="interruption"
    resp_filtered = await client.get(
        "/api/catalog/search",
        params={"q": "interruption", "kind": "setting"},
    )
    assert resp_filtered.status_code == 200
    filtered = resp_filtered.json()
    assert filtered["total"] >= 1
    assert all(item["kind"] == "setting" for item in filtered["items"])
    assert filtered["items"][0]["id"] == "setting.interruption_mode"
    assert filtered["items"][0]["target_section"] == "general"
    assert filtered["items"][0]["group"] == "options"

    # Connection lookup returns deep-link focus target
    resp_conn = await client.get(
        "/api/catalog/search",
        params={"q": "telegram", "kind": "connection"},
    )
    assert resp_conn.status_code == 200
    conn_items = resp_conn.json()["items"]
    assert any(
        item["id"] == "connection:telegram"
        and item["target_section"] == "connectors"
        and item["focus_target"] == "connector:telegram"
        for item in conn_items
    )


@pytest.mark.asyncio
async def test_catalog_search_never_leaks_mcp_secrets(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_token = "super-secret-bearer-token-99999"
    monkeypatch.setattr(
        mcp_manager,
        "_config",
        {
            "leitro-local": {
                "url": "http://127.0.0.1:9191/mcp",
                "description": "Local Leitro research MCP",
                "enabled": True,
                "headers": {"Authorization": f"Bearer {secret_token}"},
                "env": {"API_SECRET": secret_token},
            }
        },
    )
    resp = await client.get("/api/catalog/search", params={"q": "leitro", "kind": "connection"})
    assert resp.status_code == 200
    raw_text = resp.text
    assert secret_token not in raw_text
    assert "Authorization" not in raw_text
    assert "127.0.0.1:9191" not in raw_text
    assert "API_SECRET" not in raw_text
    items = resp.json()["items"]
    assert len(items) == 1
    assert items[0]["id"] == "mcp:leitro-local"
    assert items[0]["kind"] == "connection"
    assert items[0]["status"] == "enabled"
    assert items[0]["focus_target"] == "mcp:leitro-local"


@pytest.mark.asyncio
async def test_catalog_search_includes_installed_dict_skills_and_native_connectors(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.skills.manager import skill_manager

    monkeypatch.setattr(
        skill_manager,
        "list_skills",
        lambda: [
            {"name": "custom-research-skill", "description": "Workspace research helper", "enabled": True},
            {"name": "paused-skill", "description": "Temporarily disabled", "enabled": False},
        ],
    )
    resp = await client.get("/api/catalog/search", params={"q": "custom-research-skill", "kind": "skill"})
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) == 1
    assert items[0]["id"] == "skill:custom-research-skill"
    assert items[0]["subtitle"] == "Installed Skill"
    assert items[0]["status"] == "enabled"
    assert items[0]["installed"] is True

    resp_slack = await client.get("/api/catalog/search", params={"q": "slack", "kind": "connection"})
    assert resp_slack.status_code == 200
    assert any(item["id"] == "connection:slack" for item in resp_slack.json()["items"])


def test_managed_connector_field_group_help_and_options_parsing() -> None:
    definition = parse_managed_connector_definition(
        {
            "name": "research-feed",
            "provider": "research_feed",
            "description": "Research feed connector",
            "config_fields": [
                {
                    "key": "endpoint_url",
                    "label": "Endpoint URL",
                    "input": "url",
                    "group": "data",
                    "help_md": "Enter your **HTTPS** feed URL.",
                },
                {
                    "key": "poll_cadence",
                    "label": "Poll Cadence",
                    "input": "select",
                    "required": False,
                    "group": "options",
                    "options": ["hourly", "daily"],
                },
            ],
        },
        source="test.yaml",
    )
    assert len(definition.config_fields) == 2
    first, second = definition.config_fields
    assert first.group is ConnectorFieldGroup.DATA
    assert first.help_md == "Enter your **HTTPS** feed URL."
    assert second.group is ConnectorFieldGroup.OPTIONS
    assert second.options == ("hourly", "daily")
    assert second.as_metadata()["group"] == "options"
    assert second.as_metadata()["options"] == ["hourly", "daily"]


def test_managed_connector_field_rejects_invalid_group() -> None:
    with pytest.raises(ConnectorDefinitionError, match="group 'invalid' is not supported"):
        parse_managed_connector_definition(
            {
                "name": "bad-field",
                "provider": "bad",
                "config_fields": [
                    {"key": "k", "label": "K", "group": "invalid"},
                ],
            },
            source="bad.yaml",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    [
        CatalogSearchKind.CONNECTION.value,
        CatalogSearchKind.ROUTINE.value,
        CatalogSearchKind.BLUEPRINT.value,
        CatalogSearchKind.TOOL.value,
        CatalogSearchKind.SETTING.value,
    ],
)
async def test_catalog_search_skips_catalog_load_for_non_extension_kinds(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    from src.api import catalog as catalog_api

    calls = 0

    def fail_if_called() -> dict[str, list[dict[str, object]]]:
        nonlocal calls
        calls += 1
        raise AssertionError(f"_load_catalog should not be called for kind={kind}")

    monkeypatch.setattr(catalog_api, "_load_catalog", fail_if_called)

    resp = await client.get("/api/catalog/search", params={"kind": kind})
    assert resp.status_code == 200
    assert calls == 0


@pytest.mark.asyncio
async def test_catalog_search_accepts_limit_500_and_rejects_above_500(client: AsyncClient) -> None:
    resp = await client.get("/api/catalog/search", params={"limit": 500})
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["total"] >= len(payload["items"]) > 0

    resp_over = await client.get("/api/catalog/search", params={"limit": 501})
    assert resp_over.status_code == 422


@pytest.mark.asyncio
async def test_catalog_search_serializes_extra_keywords_in_tags_for_client_parity(
    client: AsyncClient,
) -> None:
    resp = await client.get("/api/catalog/search", params={"limit": 500})
    assert resp.status_code == 200
    items_by_id = {item["id"]: item for item in resp.json()["items"]}

    briefing = items_by_id["routine:daily_briefing"]
    assert {"morning", "evening", "schedule"}.issubset(set(briefing["tags"]))

    watches = items_by_id["routine:source_watches"]
    assert {"source", "feed", "research"}.issubset(set(watches["tags"]))

    pack_items = [item for item in items_by_id.values() if item["kind"] == CatalogSearchKind.PACK.value]
    assert pack_items
    assert all("plugin" in item["tags"] for item in pack_items)
