"""Focused tests for Issue #1753: Declarative browser-companion-pack for dsh-browser-agent MCP bridge."""

from __future__ import annotations

import hashlib
from pathlib import Path

from httpx import AsyncClient
import pytest
import yaml

from config.settings import settings
from src.connectors.mcp_classification import (
    REVIEWED_READ_ONLY_MCP_TOOLS,
    McpClassificationSource,
    McpStoreSource,
    McpToolApproval,
    McpToolEffect,
    McpToolKind,
    classify_mcp_tool,
    compute_mcp_server_url_digest,
    resolve_mcp_store_source,
)
from src.extensions.capability_contributions import load_toolset_preset_definition
from src.extensions.connectors import (
    ConnectorFieldGroup,
    load_managed_connector_definition,
)
from src.extensions.lifecycle import install_extension_path
from src.extensions.pack_scanner import (
    TrustSeverity,
    read_pack_text_content_safely,
    scan_pack_trust_diff,
)
from src.extensions.registry import ExtensionRegistry, default_manifest_roots_for_workspace
from src.extensions.scaffold import validate_extension_package
from src.runbooks.manager import runbook_manager
from src.skills.manager import skill_manager
from src.starter_packs.manager import starter_pack_manager
from src.tools.mcp_manager import mcp_manager
from src.workflows.manager import workflow_manager

CATALOG_EXTENSIONS_ROOT = (
    Path(__file__).resolve().parents[1] / "src" / "defaults" / "catalog-extensions"
)
PACK_ROOT = CATALOG_EXTENSIONS_ROOT / "browser-companion-pack"
PACK_ID = "seraph.browser-companion-pack"


@pytest.fixture
def isolated_extension_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate workspace and extension managers for lifecycle install tests."""
    original_skill_manager = (
        list(skill_manager._skills),
        list(skill_manager._load_errors),
        skill_manager._skills_dir,
        list(skill_manager._manifest_roots),
        skill_manager._config_path,
        set(skill_manager._disabled),
        skill_manager._registry,
    )
    original_workflow_manager = (
        list(workflow_manager._workflows),
        workflow_manager._workflows_dir,
        list(workflow_manager._manifest_roots),
        workflow_manager._config_path,
        set(workflow_manager._disabled),
        workflow_manager._registry,
    )
    original_runbook_manager = (
        list(runbook_manager._runbooks),
        runbook_manager._runbooks_dir,
        list(runbook_manager._manifest_roots),
        runbook_manager._registry,
    )
    original_starter_pack_manager = (
        list(starter_pack_manager._packs),
        starter_pack_manager._legacy_path,
        list(starter_pack_manager._manifest_roots),
        starter_pack_manager._registry,
    )
    original_mcp_manager = (
        dict(mcp_manager._config),
        dict(mcp_manager._status),
        dict(mcp_manager._clients),
        dict(mcp_manager._tools),
        mcp_manager._config_path,
    )

    workspace = tmp_path / "workspace"
    (workspace / "skills").mkdir(parents=True)
    (workspace / "workflows").mkdir()
    (workspace / "runbooks").mkdir()
    manifest_roots = default_manifest_roots_for_workspace(str(workspace))

    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    skill_manager.init(str(workspace / "skills"), manifest_roots=manifest_roots)
    workflow_manager.init(str(workspace / "workflows"), manifest_roots=manifest_roots)
    runbook_manager.init(str(workspace / "runbooks"), manifest_roots=manifest_roots)
    starter_pack_manager.init(str(workspace / "starter-packs.json"), manifest_roots=manifest_roots)
    mcp_manager.disconnect_all()
    mcp_manager._config = {}
    mcp_manager._status = {}
    mcp_manager._tools = {}
    mcp_manager._config_path = str(workspace / "mcp-servers.json")

    yield workspace

    (
        skill_manager._skills,
        skill_manager._load_errors,
        skill_manager._skills_dir,
        skill_manager._manifest_roots,
        skill_manager._config_path,
        skill_manager._disabled,
        skill_manager._registry,
    ) = original_skill_manager
    (
        workflow_manager._workflows,
        workflow_manager._workflows_dir,
        workflow_manager._manifest_roots,
        workflow_manager._config_path,
        workflow_manager._disabled,
        workflow_manager._registry,
    ) = original_workflow_manager
    (
        runbook_manager._runbooks,
        runbook_manager._runbooks_dir,
        runbook_manager._manifest_roots,
        runbook_manager._registry,
    ) = original_runbook_manager
    (
        starter_pack_manager._packs,
        starter_pack_manager._legacy_path,
        starter_pack_manager._manifest_roots,
        starter_pack_manager._registry,
    ) = original_starter_pack_manager
    mcp_manager.disconnect_all()
    (
        mcp_manager._config,
        mcp_manager._status,
        mcp_manager._clients,
        mcp_manager._tools,
        mcp_manager._config_path,
    ) = original_mcp_manager


def test_browser_companion_pack_discovered_in_default_catalog() -> None:
    assert PACK_ROOT.is_dir()
    assert not (PACK_ROOT / "mcp").exists()

    registry = ExtensionRegistry(
        manifest_roots=[str(CATALOG_EXTENSIONS_ROOT)],
        skill_dirs=[],
        workflow_dirs=[],
        mcp_runtime=None,
    )
    snapshot = registry.snapshot()
    assert not snapshot.load_errors, f"Unexpected load errors: {snapshot.load_errors}"

    matching = [ext for ext in snapshot.extensions if ext.manifest and ext.manifest.id == PACK_ID]
    assert len(matching) == 1
    ext = matching[0]
    assert ext.manifest is not None
    assert ext.manifest.display_name == "Browser Companion Pack (dsh-browser-agent)"
    contributed = ext.manifest.contributed_types()
    assert contributed == {"managed_connectors", "toolset_presets"}
    assert "mcp_servers" not in contributed


def test_browser_companion_pack_validates_with_zero_errors() -> None:
    report = validate_extension_package(PACK_ROOT)
    assert report.ok, f"Doctor issues: {report.results} / load_errors={report.load_errors}"
    assert not report.load_errors
    assert len(report.results) == 1
    assert report.results[0].extension_id == PACK_ID
    assert report.results[0].issues == []


def test_browser_companion_pack_installs_cleanly_via_lifecycle(
    isolated_extension_workspace: Path,
) -> None:
    installed = install_extension_path(str(PACK_ROOT))
    assert installed["id"] == PACK_ID
    assert installed["location"] == "workspace"
    assert installed["doctor_ok"] is True

    installed_manifest = (
        isolated_extension_workspace
        / "extensions"
        / "seraph-browser-companion-pack"
        / "manifest.yaml"
    )
    assert installed_manifest.is_file()
    # Must not register a loopback MCP server that would violate site_policy.py
    assert mcp_manager._config == {}


def test_browser_companion_pack_passes_trust_diff_with_zero_high_or_critical() -> None:
    pack_text = read_pack_text_content_safely(PACK_ROOT)
    manifest_payload = yaml.safe_load((PACK_ROOT / "manifest.yaml").read_text(encoding="utf-8"))
    report = scan_pack_trust_diff(content=pack_text, manifest=manifest_payload)

    high_or_critical = [
        finding
        for finding in report.findings
        if finding.severity in {TrustSeverity.HIGH, TrustSeverity.CRITICAL}
    ]
    assert not high_or_critical, f"Unexpected HIGH/CRITICAL findings: {high_or_critical}"
    assert report.highest_severity not in {TrustSeverity.HIGH, TrustSeverity.CRITICAL}
    assert report.requires_reapproval is False


def test_browser_companion_preset_and_connector_are_disabled_honest_and_fail_closed() -> None:
    preset_def = load_toolset_preset_definition(
        PACK_ROOT / "presets" / "toolset" / "browser-companion.yaml"
    )
    assert preset_def.name == "browser-companion"
    assert preset_def.enabled is False
    assert preset_def.mode == "strict"
    assert preset_def.include_tools == ()

    managed_yaml_path = PACK_ROOT / "connectors" / "managed" / "browser-companion.yaml"
    raw_managed = yaml.safe_load(managed_yaml_path.read_text(encoding="utf-8"))
    assert raw_managed["enabled"] is False
    assert raw_managed["classification"]["access_mode"] == "ask_every_time"
    assert raw_managed["classification"]["operator_pinned"] is False
    assert raw_managed["classification"]["ambient_credentials"] is False
    assert isinstance(raw_managed["options"], dict)
    assert raw_managed["options"]["approval_posture"] == ["ask_every_time"]
    help_md = raw_managed["help_md"]
    assert "site_policy.py" in help_md
    assert "ask_every_time" in help_md
    assert "REVIEWED_READ_ONLY_MCP_TOOLS" in help_md
    assert "operator_read_pins" in help_md

    managed_def = load_managed_connector_definition(managed_yaml_path)
    assert managed_def.name == "browser-companion"
    assert managed_def.provider == "dsh_browser_agent"
    assert managed_def.enabled is False
    assert managed_def.runtime_adapter is None
    assert all(field.secret is False for field in managed_def.config_fields)
    groups = {field.group for field in managed_def.config_fields}
    assert ConnectorFieldGroup.DATA in groups
    assert ConnectorFieldGroup.OPTIONS in groups

    # Verify REVIEWED_READ_ONLY_MCP_TOOLS is empty and mcp_classification.py fails closed
    # for PACK_MANAGED (source="extension") and URL-less stdio servers even with operator_read_pins.
    assert len(REVIEWED_READ_ONLY_MCP_TOOLS) == 0
    schema_digest = hashlib.sha256(b"browser_snapshot:v1").hexdigest()
    example_url = "https://mcp.browser-companion.example/mcp"
    pack_managed_cfg = {
        "source": "extension",
        "url": example_url,
        "enabled": False,
        "operator_read_pins": {
            "browser_snapshot": {
                "schema_digest": schema_digest,
                "server_url_digest": compute_mcp_server_url_digest(example_url),
                "server_url": example_url,
            }
        },
    }
    assert resolve_mcp_store_source(pack_managed_cfg) is McpStoreSource.PACK_MANAGED
    pack_decision = classify_mcp_tool(
        server_id="browser-companion",
        tool_name="browser_snapshot",
        schema_digest=schema_digest,
        server_config=pack_managed_cfg,
    )
    assert pack_decision.kind is McpToolKind.SEND
    assert pack_decision.effect is McpToolEffect.EXTERNAL_WRITE
    assert pack_decision.approval is McpToolApproval.ASK_EVERY_TIME
    assert pack_decision.source is McpClassificationSource.DEFAULT_SEND

    urlless_stdio_cfg = {
        "source": "manual",
        "command": "node",
        "args": ["packages/browser/mcp-server/bin/dsh-browser-mcp.mjs"],
        "operator_read_pins": {
            "browser_snapshot": {
                "schema_digest": schema_digest,
                "server_url_digest": compute_mcp_server_url_digest(example_url),
            }
        },
    }
    stdio_decision = classify_mcp_tool(
        server_id="browser-companion",
        tool_name="browser_snapshot",
        schema_digest=schema_digest,
        server_config=urlless_stdio_cfg,
    )
    assert stdio_decision.kind is McpToolKind.SEND
    assert stdio_decision.effect is McpToolEffect.EXTERNAL_WRITE
    assert stdio_decision.approval is McpToolApproval.ASK_EVERY_TIME
    assert stdio_decision.source is McpClassificationSource.DEFAULT_SEND


@pytest.mark.asyncio
async def test_catalog_search_and_catalog_api_surface_browser_companion_pack(
    client: AsyncClient,
) -> None:
    search_resp = await client.get(
        "/api/catalog/search",
        params={"q": "browser-companion", "kind": "pack"},
    )
    assert search_resp.status_code == 200
    payload = search_resp.json()
    assert payload["total"] >= 1
    assert any(
        item["id"] == f"pack:{PACK_ID}"
        and item["kind"] == "pack"
        and item["target_section"] == "extensions"
        for item in payload["items"]
    )

    dsh_search_resp = await client.get(
        "/api/catalog/search",
        params={"q": "dsh-browser-agent", "kind": "pack"},
    )
    assert dsh_search_resp.status_code == 200
    assert any(item["id"] == f"pack:{PACK_ID}" for item in dsh_search_resp.json()["items"])

    catalog_resp = await client.get("/api/catalog")
    assert catalog_resp.status_code == 200
    pack_item = next(
        (item for item in catalog_resp.json()["items"] if item.get("catalog_id") == PACK_ID),
        None,
    )
    assert pack_item is not None
    assert pack_item["type"] == "extension_pack"
    assert pack_item["kind"] == "connector-pack"
    assert pack_item["bundled"] is True
    assert pack_item["doctor_ok"] is True
    assert pack_item["diagnostics_summary"]["issue_count"] == 0
