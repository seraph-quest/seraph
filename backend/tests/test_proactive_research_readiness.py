"""Focused unit & API tests for Live Agency & Proactive Research readiness (#1786)."""

from __future__ import annotations

from datetime import UTC, datetime
import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException, Request, Response
from httpx import ASGITransport, AsyncClient
import pytest

from config.settings import settings
from src.api import proactive_research as readiness_api
from src.api.proactive_research import (
    BROWSER_COMPANION_FOCUS_TARGET,
    BROWSER_COMPANION_PACK_ID,
    DAILY_BRIEFING_JOB_ID,
    ProactiveResearchReadinessResponse,
    RESEARCH_DOSSIER_DAILY_JOB_ID,
    ReadinessState,
)
from src.auth.service import AuthenticatedOperator, authenticate_token
from src.db.engine import get_session
from src.db.models import OperatorIdentity, OperatorSession
from src.nodes.mesh import (
    DeviceMeshSnapshot,
    MeshNodeKind,
    MeshNodeStatus,
    MeshNodeSummary,
    MeshPlatform,
    NodeCapability,
    NodeCapabilityKind,
    NodeCapabilityRiskTier,
    NodeCapabilityState,
)
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.workflows.proactive_research import (
    INBOX_CAPTURE_DIGEST_TEMPLATE_ID,
    build_and_persist_daily_dossier,
    build_research_blueprint_engine,
)
from tests.support.application import serving_app

ORIGIN = "http://localhost:3001"
TEST_TOKEN = "readiness-operator-token"


@pytest.fixture
async def operator_auth_cookies(db, monkeypatch, tmp_path: Path) -> dict[str, str]:
    monkeypatch.setattr(settings, "operator_auth_secret", "readiness-test-secret")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test,localhost,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN)
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    async with get_session() as session:
        identity = OperatorIdentity()
        session.add(identity)
        await session.flush()
        session.add(
            OperatorSession(
                operator_identity_id=identity.id,
                token_hash=hashlib.sha256(TEST_TOKEN.encode("utf-8")).hexdigest(),
                idle_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
                absolute_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
            )
        )
    await authenticate_token(TEST_TOKEN, touch=False)
    return {settings.operator_auth_cookie_name: TEST_TOKEN}


async def test_readiness_endpoint_fails_closed_when_unauthenticated(
    operator_auth_cookies: dict[str, str],
) -> None:
    app = serving_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            "/api/proactive-research/readiness",
            headers={"Origin": ORIGIN},
        )
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://evil.example",
        cookies=operator_auth_cookies,
    ) as bad_host_client:
        forbidden = await bad_host_client.get(
            "/api/proactive-research/readiness",
            headers={"Origin": ORIGIN},
        )
    assert resp.status_code == 401
    assert forbidden.status_code == 403


async def test_readiness_endpoint_fails_closed_when_missing_capability_grant() -> None:
    principal = TrustPrincipal(
        principal_id="op-no-grant",
        principal_type=PrincipalType.OPERATOR,
        authenticated=True,
        revoked=False,
        operator_session_id="sess-no-grant",
        grants=(AuthorityGrant.INGRESS,),
    )
    operator = AuthenticatedOperator(
        session_id="sess-no-grant",
        principal=principal,
        idle_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
        absolute_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
    )
    scope: dict[str, Any] = {
        "type": "http",
        "method": "GET",
        "path": "/api/proactive-research/readiness",
        "headers": [],
    }
    request = Request(scope)
    request.state.operator = operator
    response = Response()

    with pytest.raises(HTTPException) as exc_info:
        await readiness_api.get_proactive_research_readiness(request, response)
    assert exc_info.value.status_code == 401


async def test_readiness_endpoint_reports_honest_defaults_with_zero_external_calls(
    operator_auth_cookies: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbid_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("External network call must not occur during readiness check")

    monkeypatch.setattr("httpx.HTTPTransport.handle_request", _forbid_network)
    monkeypatch.setattr("httpx.AsyncHTTPTransport.handle_async_request", _forbid_network)

    app = serving_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies=operator_auth_cookies,
    ) as client:
        resp = await client.get(
            "/api/proactive-research/readiness",
            headers={"Origin": ORIGIN},
        )

    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"

    parsed = ProactiveResearchReadinessResponse.model_validate(resp.json())
    assert parsed.overall_status is ReadinessState.NEEDS_SETUP

    assert parsed.paired_edge_nodes.status is ReadinessState.NEEDS_SETUP
    assert parsed.paired_edge_nodes.paired_node_count == 0
    assert parsed.paired_edge_nodes.online_node_count == 0
    assert parsed.paired_edge_nodes.browser_relay_ready is False
    assert parsed.paired_edge_nodes.target_section == "devices"

    assert parsed.browser_companion_pack.pack_id == BROWSER_COMPANION_PACK_ID
    assert parsed.browser_companion_pack.catalog_available is True
    assert parsed.browser_companion_pack.installed is False
    assert parsed.browser_companion_pack.enabled is False
    assert parsed.browser_companion_pack.status is ReadinessState.NEEDS_SETUP
    assert parsed.browser_companion_pack.target_section == "extensions"
    assert parsed.browser_companion_pack.focus_target == BROWSER_COMPANION_FOCUS_TARGET

    connector_by_id = {item.id: item for item in parsed.connectors}
    assert set(connector_by_id) == {"github", "gmail", "google_calendar", "telegram"}
    for item in parsed.connectors:
        assert item.status is ReadinessState.NEEDS_SETUP
        assert item.target_section == "connectors"
        assert item.focus_target == item.id

    assert parsed.daily_loop.status is ReadinessState.NEEDS_SETUP
    assert parsed.daily_loop.configured_instance_count == 0
    assert parsed.daily_loop.enabled_instance_count == 0
    assert parsed.daily_loop.last_dossier_at is None


async def test_readiness_endpoint_reports_ready_state_when_all_pillars_are_live(
    operator_auth_cookies: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # 1. Online paired Mac edge node advertising browser relay capability
    online_mac = MeshNodeSummary(
        node_id="macbook-pro",
        label="MacBook Pro",
        kind=MeshNodeKind.DESKTOP_DAEMON,
        platform=MeshPlatform.MACOS,
        status=MeshNodeStatus.ONLINE,
        paired=True,
        revoked=False,
        can_dispatch=True,
        can_revoke=True,
        action_authority=True,
        capabilities=("media.ingest", "browser"),
        mcp_servers=("dsh-browser-agent",),
        typed_capabilities=(
            NodeCapability(
                id="browser:dsh",
                kind=NodeCapabilityKind.BROWSER,
                target_node_id="macbook-pro",
                display_name="Browser Relay",
                state=NodeCapabilityState.READY,
                risk_tier=NodeCapabilityRiskTier.APPROVAL_REQUIRED,
            ),
        ),
    )
    monkeypatch.setattr(
        readiness_api,
        "build_device_mesh",
        lambda _op: DeviceMeshSnapshot(
            generated_at="2026-12-26T06:00:00Z",
            nodes=(online_mac,),
            online_count=1,
            total_count=1,
        ),
    )

    # 2. Browser companion pack installed & enabled in workspace
    pack_dir = tmp_path / "extensions" / "browser-companion-pack"
    pack_dir.mkdir(parents=True, exist_ok=True)
    catalog_pack_manifest = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "defaults"
        / "catalog-extensions"
        / "browser-companion-pack"
        / "manifest.yaml"
    )
    (pack_dir / "manifest.yaml").write_text(
        catalog_pack_manifest.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        readiness_api,
        "default_manifest_roots_for_workspace",
        lambda _ws: [str(tmp_path / "extensions")],
    )
    monkeypatch.setattr(
        readiness_api,
        "load_extension_state_payload",
        lambda: {"extensions": {BROWSER_COMPANION_PACK_ID: {"enabled": True}}},
    )

    # 3. Personal connectors: github ready, gmail needs_reconnect (offline), telegram active
    async def _fake_list_connections(self: Any, owner: Any) -> list[dict[str, Any]]:
        return [
            {"connector_id": "github", "state": "ready", "connection_id": "c-gh"},
            {"connector_id": "gmail", "state": "needs_reconnect", "connection_id": "c-gm"},
        ]

    monkeypatch.setattr(readiness_api.ConnectionDirectory, "list", _fake_list_connections)

    async def _fake_tg_status(**_kwargs: Any) -> dict[str, Any]:
        return {"configured": True, "pairing_state": "active"}

    monkeypatch.setattr(readiness_api.default_telegram_transport, "status", _fake_tg_status)

    # 4. Daily loop: enabled blueprint instance + scheduler jobs + persisted dossier
    engine = build_research_blueprint_engine(workspace_dir=tmp_path)
    engine.upsert_instance(
        instance_id="daily-inbox-digest",
        template_id=INBOX_CAPTURE_DIGEST_TEMPLATE_ID,
        name="Daily Inbox Digest",
        input_values={"tags": ["research"]},
        enabled=True,
    )
    dossier = build_and_persist_daily_dossier(
        workspace_dir=tmp_path,
        dossier_date="2026-12-26",
        blueprint_receipts=[],
        inbox_captures=[],
    )

    class _FakeScheduler:
        def get_job(self, job_id: str) -> Any:
            if job_id in {RESEARCH_DOSSIER_DAILY_JOB_ID, DAILY_BRIEFING_JOB_ID}:
                return SimpleNamespace(id=job_id)
            return None

    monkeypatch.setattr(readiness_api, "get_scheduler", lambda: _FakeScheduler())

    app = serving_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies=operator_auth_cookies,
    ) as client:
        resp = await client.get(
            "/api/proactive-research/readiness",
            headers={"Origin": ORIGIN},
        )

    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"

    parsed = ProactiveResearchReadinessResponse.model_validate(resp.json())
    assert parsed.overall_status is ReadinessState.READY

    assert parsed.paired_edge_nodes.status is ReadinessState.READY
    assert parsed.paired_edge_nodes.paired_node_count == 1
    assert parsed.paired_edge_nodes.online_node_count == 1
    assert parsed.paired_edge_nodes.browser_relay_ready is True

    assert parsed.browser_companion_pack.status is ReadinessState.READY
    assert parsed.browser_companion_pack.installed is True
    assert parsed.browser_companion_pack.enabled is True

    connector_by_id = {item.id: item for item in parsed.connectors}
    assert connector_by_id["github"].status is ReadinessState.READY
    assert connector_by_id["gmail"].status is ReadinessState.OFFLINE
    assert connector_by_id["google_calendar"].status is ReadinessState.NEEDS_SETUP
    assert connector_by_id["telegram"].status is ReadinessState.READY

    assert parsed.daily_loop.status is ReadinessState.READY
    assert parsed.daily_loop.configured_instance_count == 1
    assert parsed.daily_loop.enabled_instance_count == 1
    assert parsed.daily_loop.dossier_scheduler_ready is True
    assert parsed.daily_loop.morning_briefing_scheduler_ready is True
    assert parsed.daily_loop.last_dossier_date == "2026-12-26"
    assert parsed.daily_loop.last_dossier_at == dossier.generated_at


async def test_readiness_endpoint_reports_offline_edge_node_honestly(
    operator_auth_cookies: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    offline_mac = MeshNodeSummary(
        node_id="macbook-offline",
        label="MacBook Offline",
        kind=MeshNodeKind.DESKTOP_DAEMON,
        platform=MeshPlatform.MACOS,
        status=MeshNodeStatus.OFFLINE,
        paired=True,
        revoked=False,
        can_dispatch=True,
        can_revoke=True,
        action_authority=False,
    )
    monkeypatch.setattr(
        readiness_api,
        "build_device_mesh",
        lambda _op: DeviceMeshSnapshot(
            generated_at="2026-12-26T06:00:00Z",
            nodes=(offline_mac,),
            online_count=0,
            total_count=1,
        ),
    )

    app = serving_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies=operator_auth_cookies,
    ) as client:
        resp = await client.get(
            "/api/proactive-research/readiness",
            headers={"Origin": ORIGIN},
        )

    assert resp.status_code == 200
    parsed = ProactiveResearchReadinessResponse.model_validate(resp.json())
    assert parsed.paired_edge_nodes.status is ReadinessState.OFFLINE
    assert parsed.paired_edge_nodes.paired_node_count == 1
    assert parsed.paired_edge_nodes.online_node_count == 0
    assert parsed.paired_edge_nodes.browser_relay_ready is False
