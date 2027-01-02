"""Focused unit & API tests for Live Agency & Proactive Research readiness (#1786)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
from pathlib import Path
import shutil
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException, Request, Response
from httpx import ASGITransport, AsyncClient
import pytest

from config.settings import settings
from src.api import proactive_research as readiness_api
from src.api.proactive_research import (
    BROWSER_COMPANION_CONNECTOR_REF,
    BROWSER_COMPANION_FOCUS_TARGET,
    BROWSER_COMPANION_PACK_ID,
    DAILY_BRIEFING_JOB_ID,
    ProactiveResearchReadinessResponse,
    RESEARCH_DOSSIER_DAILY_JOB_ID,
    ReadinessState,
)
from src.auth.service import AuthenticatedOperator, authenticate_token
from src.db.engine import get_session
from src.db.models import (
    GitHubFollowthroughConnection,
    GoogleServiceConnection,
    MailReadConsent,
    OperatorIdentity,
    OperatorSession,
    TelegramTransportState,
)
from src.scheduler.jobs.research_dossier_daily import (
    register_dossier_schedule_grant,
    reset_dossier_schedule_grants,
)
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
CATALOG_PACK_DIR = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "defaults"
    / "catalog-extensions"
    / "browser-companion-pack"
)


@pytest.fixture
async def operator_auth_context(
    db, monkeypatch, tmp_path: Path
) -> tuple[dict[str, str], AuthenticatedOperator]:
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
    operator = await authenticate_token(TEST_TOKEN, touch=False)
    assert operator is not None
    return {settings.operator_auth_cookie_name: TEST_TOKEN}, operator


async def test_readiness_endpoint_fails_closed_when_unauthenticated(
    operator_auth_context: tuple[dict[str, str], AuthenticatedOperator],
) -> None:
    cookies, _ = operator_auth_context
    app = serving_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            "/api/proactive-research/readiness",
            headers={"Origin": ORIGIN},
        )
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://evil.example",
        cookies=cookies,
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
    operator_auth_context: tuple[dict[str, str], AuthenticatedOperator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cookies, _ = operator_auth_context

    def _forbid_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("External network call must not occur during readiness check")

    monkeypatch.setattr("httpx.HTTPTransport.handle_request", _forbid_network)
    monkeypatch.setattr("httpx.AsyncHTTPTransport.handle_async_request", _forbid_network)

    app = serving_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies=cookies,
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
    assert set(connector_by_id) == {"github", "gmail", "google_calendar", "slack", "m365", "telegram"}
    for item in parsed.connectors:
        assert item.status is ReadinessState.NEEDS_SETUP
        assert item.target_section == "connectors"
        assert item.focus_target == item.id

    assert parsed.daily_loop.status is ReadinessState.NEEDS_SETUP
    assert parsed.daily_loop.configured_instance_count == 0
    assert parsed.daily_loop.enabled_instance_count == 0
    assert parsed.daily_loop.last_dossier_at is None


async def test_readiness_endpoint_reads_real_legacy_connector_rows_and_all_ready_pillars(
    operator_auth_context: tuple[dict[str, str], AuthenticatedOperator],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cookies, operator = operator_auth_context
    now = datetime.now(UTC)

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

    # 2. Browser companion pack installed & connector explicitly enabled via connector_state override
    pack_dir = tmp_path / "extensions" / "browser-companion-pack"
    shutil.copytree(CATALOG_PACK_DIR, pack_dir)
    monkeypatch.setattr(
        readiness_api,
        "default_manifest_roots_for_workspace",
        lambda _ws: [str(tmp_path / "extensions")],
    )
    monkeypatch.setattr(
        readiness_api,
        "load_extension_state_payload",
        lambda: {
            "extensions": {
                BROWSER_COMPANION_PACK_ID: {
                    "connector_state": {
                        BROWSER_COMPANION_CONNECTOR_REF: {"enabled": True},
                    }
                }
            }
        },
    )

    # 3. Real legacy DB rows for GitHub, Gmail, Google Calendar, and Telegram
    async with get_session() as session:
        session.add(
            GitHubFollowthroughConnection(
                owner_principal_id=operator.principal.principal_id,
                repository="seraph-quest/seraph",
                mode="enabled",
                consent_issued_at=now - timedelta(hours=1),
                consent_revoked_at=None,
            )
        )
        gmail_conn = GoogleServiceConnection(
            owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id,
            service="gmail_readonly",
            label="operator@example.com",
            vault_secret_key="vault:gmail:test-1",
            setup_idempotency_key="setup-gmail-1",
            state="active",
        )
        session.add(gmail_conn)
        await session.flush()
        session.add(
            MailReadConsent(
                owner_principal_id=operator.principal.principal_id,
                owner_session_id=operator.session_id,
                connection_id=gmail_conn.connection_id,
                connection_revision=gmail_conn.revision,
                goal_id="goal-readiness-test",
                state="active",
                source_read_allowed=True,
                expires_at=now + timedelta(days=7),
            )
        )
        session.add(
            GoogleServiceConnection(
                owner_principal_id=operator.principal.principal_id,
                owner_session_id=operator.session_id,
                service="calendar_readonly",
                label="operator@example.com",
                vault_secret_key="vault:cal:test-1",
                setup_idempotency_key="setup-cal-1",
                state="degraded",
            )
        )
        session.add(
            TelegramTransportState(
                id="telegram",
                owner_principal_id=operator.principal.principal_id,
                operator_session_id=operator.session_id,
                operator_id=1001,
                chat_id=999888,
                pairing_id="pair-1",
                pairing_state="active",
                pairing_expires_at=now + timedelta(days=7),
                token_secret_ref="vault:telegram:bot",
                transit_consent_reference="consent-transit-1",
                transit_consent_expires_at=now + timedelta(days=7),
                revoked_at=None,
            )
        )

    # 4. Daily loop: enabled blueprint instance + scheduler jobs + active schedule grant + persisted dossier
    register_dossier_schedule_grant(
        owner_principal_id=operator.principal.principal_id,
        operator_session_id=operator.session_id,
        expires_at=now + timedelta(days=7),
    )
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
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            cookies=cookies,
        ) as client:
            resp = await client.get(
                "/api/proactive-research/readiness",
                headers={"Origin": ORIGIN},
            )
    finally:
        reset_dossier_schedule_grants()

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
    assert connector_by_id["gmail"].status is ReadinessState.READY
    assert connector_by_id["google_calendar"].status is ReadinessState.OFFLINE
    assert connector_by_id["telegram"].status is ReadinessState.READY

    assert parsed.daily_loop.status is ReadinessState.READY
    assert parsed.daily_loop.configured_instance_count == 1
    assert parsed.daily_loop.enabled_instance_count == 1
    assert parsed.daily_loop.dossier_scheduler_ready is True
    assert parsed.daily_loop.morning_briefing_scheduler_ready is True
    assert parsed.daily_loop.last_dossier_date == "2026-12-26"
    assert parsed.daily_loop.last_dossier_at == dossier.generated_at


async def test_installed_browser_pack_disabled_by_default_reports_needs_setup(
    operator_auth_context: tuple[dict[str, str], AuthenticatedOperator],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cookies, _ = operator_auth_context

    # Installed pack with NO connector_state override must honor YAML enabled: false
    pack_dir = tmp_path / "extensions" / "browser-companion-pack"
    shutil.copytree(CATALOG_PACK_DIR, pack_dir)
    monkeypatch.setattr(
        readiness_api,
        "default_manifest_roots_for_workspace",
        lambda _ws: [str(tmp_path / "extensions")],
    )
    monkeypatch.setattr(readiness_api, "load_extension_state_payload", lambda: {"extensions": {}})

    app = serving_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies=cookies,
    ) as client:
        resp = await client.get(
            "/api/proactive-research/readiness",
            headers={"Origin": ORIGIN},
        )

    assert resp.status_code == 200
    parsed = ProactiveResearchReadinessResponse.model_validate(resp.json())
    assert parsed.browser_companion_pack.installed is True
    assert parsed.browser_companion_pack.enabled is False
    assert parsed.browser_companion_pack.status is ReadinessState.NEEDS_SETUP


async def test_telegram_expired_pairing_and_missing_consent_are_never_ready(
    operator_auth_context: tuple[dict[str, str], AuthenticatedOperator],
) -> None:
    cookies, operator = operator_auth_context
    now = datetime.now(UTC)

    # Case 1: active pairing_state + token, but pairing_expires_at is in the past -> OFFLINE
    async with get_session() as session:
        session.add(
            TelegramTransportState(
                id="telegram",
                owner_principal_id=operator.principal.principal_id,
                operator_session_id=operator.session_id,
                operator_id=1001,
                chat_id=999888,
                pairing_id="pair-expired",
                pairing_state="active",
                pairing_expires_at=now - timedelta(minutes=5),
                token_secret_ref="vault:telegram:bot",
                transit_consent_reference="consent-transit-1",
                transit_consent_expires_at=now + timedelta(days=7),
            )
        )

    app = serving_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies=cookies,
    ) as client:
        expired_resp = await client.get(
            "/api/proactive-research/readiness",
            headers={"Origin": ORIGIN},
        )
    expired_tg = {
        c.id: c
        for c in ProactiveResearchReadinessResponse.model_validate(expired_resp.json()).connectors
    }["telegram"]
    assert expired_tg.status is ReadinessState.OFFLINE
    assert "expired" in expired_tg.detail.lower()

    # Case 2: future pairing, but transit consent is missing -> NEEDS_SETUP
    async with get_session() as session:
        row = await session.get(TelegramTransportState, "telegram")
        assert row is not None
        row.pairing_expires_at = now + timedelta(days=7)
        row.transit_consent_reference = None
        row.transit_consent_expires_at = None

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies=cookies,
    ) as client:
        no_consent_resp = await client.get(
            "/api/proactive-research/readiness",
            headers={"Origin": ORIGIN},
        )
    no_consent_tg = {
        c.id: c
        for c in ProactiveResearchReadinessResponse.model_validate(no_consent_resp.json()).connectors
    }["telegram"]
    assert no_consent_tg.status is ReadinessState.NEEDS_SETUP
    assert "consent" in no_consent_tg.detail.lower()


async def test_per_pillar_failure_degrades_fail_closed_without_http_500_or_path_leak(
    operator_auth_context: tuple[dict[str, str], AuthenticatedOperator],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cookies, _ = operator_auth_context

    def _boom(_op: Any) -> Any:
        raise OSError("failed reading /Users/secret/private/state.json")

    monkeypatch.setattr(readiness_api, "build_device_mesh", _boom)

    app = serving_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies=cookies,
    ) as client:
        resp = await client.get(
            "/api/proactive-research/readiness",
            headers={"Origin": ORIGIN},
        )

    assert resp.status_code == 200
    parsed = ProactiveResearchReadinessResponse.model_validate(resp.json())
    assert parsed.paired_edge_nodes.status is ReadinessState.OFFLINE
    assert "/Users/secret" not in parsed.paired_edge_nodes.detail
    assert len(parsed.connectors) == 6


def test_telegram_expiry_utc_offset_boundary_malformed_and_zero_chat_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixed_utc = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)

    class _OffsetClock:
        def now(self, tz: Any = None) -> datetime:
            # Verify get_clock().now(timezone.utc) is called with UTC tzinfo.
            assert tz is UTC
            return fixed_utc.astimezone(tz)

    monkeypatch.setattr(readiness_api, "get_clock", lambda: _OffsetClock())

    base_payload: dict[str, Any] = {
        "configured": True,
        "pairing_state": "active",
        "chat_id": 12345,
        "revoked_at": None,
        "consent": {"telegram_transit": {"configured": True, "state": "active"}},
    }

    # 13:59+02:00 == 11:59Z -> already expired relative to 12:00Z!
    expired_status, _ = readiness_api._assess_telegram_payload(
        {**base_payload, "pairing_expires_at": "2026-12-26T13:59:00+02:00"}
    )
    assert expired_status is ReadinessState.OFFLINE

    # 07:01-05:00 == 12:01Z -> still valid relative to 12:00Z!
    valid_status, _ = readiness_api._assess_telegram_payload(
        {**base_payload, "pairing_expires_at": "2026-12-26T07:01:00-05:00"}
    )
    assert valid_status is ReadinessState.READY

    # Malformed non-empty pairing_expires_at fails closed to OFFLINE
    malformed_status, _ = readiness_api._assess_telegram_payload(
        {**base_payload, "pairing_expires_at": "not-a-timestamp"}
    )
    assert malformed_status is ReadinessState.OFFLINE

    # chat_id == 0 is rejected (NEEDS_SETUP, never READY)
    zero_chat_status, _ = readiness_api._assess_telegram_payload({**base_payload, "chat_id": 0})
    assert zero_chat_status is ReadinessState.NEEDS_SETUP

    # SDK failure with disconnected legacy state reports unavailable (not needs reconnect)
    unavailable_status, unavailable_detail = readiness_api._combine_connector_status(
        sdk_entries=[],
        legacy_summary=None,
        extra_unavailable=True,
    )
    assert unavailable_status is ReadinessState.OFFLINE
    assert "unavailable" in unavailable_detail.lower()
