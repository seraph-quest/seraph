"""Slice P9 tests: specialist team manifest/API (#1322) and M365 read-only provider (#1311)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.agent.team_manifest import (
    TeamHandoffRule,
    TeamManifest,
    TeamRoleDomain,
    TeamRoleManifest,
    default_team_manifest,
    validate_team_manifest,
)
from src.api.teams import router as teams_router
from src.auth.service import AuthenticatedOperator
from src.connectors.evidence import validate_items
from src.connectors.m365_provider import (
    M365_GRAPH_BASE,
    M365ConnectorProvider,
    load_m365_manifest,
    m365_oauth_endpoints,
)
from src.connectors.runner import ReadContext, ReadRequest
from src.connectors.sdk import ConnectorRefused, ConnectorRequest, ConnectorResponse
from src.db.engine import get_session
from src.db.models import WorkflowRunState
from src.runtime_plugins.agent_turns import CHILD_TURN_JOB_KIND
from src.security.trust_contract import PrincipalType, TrustPrincipal
from tests.support.clock import fake_clock  # noqa: F401 - fixture
from tests.support.network import deny_sockets  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("deny_sockets")


def _make_operator(
    principal_id: str = "op-1",
    session_id: str = "sess-1",
    *,
    principal_type: PrincipalType = PrincipalType.OPERATOR,
) -> AuthenticatedOperator:
    now = datetime.now(timezone.utc)
    principal = TrustPrincipal(
        principal_id=principal_id,
        principal_type=principal_type,
        session_id=session_id,
        operator_session_id=session_id,
        authenticated=True,
        revoked=False,
    )
    return AuthenticatedOperator(
        principal=principal,
        session_id=session_id,
        idle_expires_at=now + timedelta(hours=1),
        absolute_expires_at=now + timedelta(hours=8),
    )


def _make_app(operator: AuthenticatedOperator | None) -> FastAPI:
    app = FastAPI()

    @app.middleware("http")
    async def attach_operator(request, call_next):
        if operator is not None:
            request.state.operator = operator
        return await call_next(request)

    app.include_router(teams_router, prefix="/api")
    return app


def test_default_team_manifest_is_valid_least_privilege() -> None:
    manifest = default_team_manifest()
    result = validate_team_manifest(manifest)
    assert result.valid is True
    assert result.issues == ()
    assert set(result.digests_map().keys()) == {r.role_id for r in manifest.roles}


def test_team_manifest_refuses_authority_widening_cycles_domain_mismatch_and_dynamic_presets() -> None:
    widened = TeamManifest(
        team_id="bad_team",
        roles=(
            TeamRoleManifest(
                role_id="memory_keeper",
                preset_id="specialist.memory_keeper",
                domain=TeamRoleDomain.FILES,  # domain mismatch
                description="Widened role",
                allowed_tools=("view_soul", "execute_code"),
                max_steps=3,
            ),
            TeamRoleManifest(
                role_id="goal_planner",
                preset_id="specialist.goal_planner",
                domain=TeamRoleDomain.GOALS,
                description="Goals role",
                allowed_tools=("get_goals",),
                max_steps=9,
            ),
        ),
        handoffs=(
            TeamHandoffRule(from_role="memory_keeper", to_role="goal_planner", reason="Plan"),
            TeamHandoffRule(from_role="goal_planner", to_role="memory_keeper", reason="Cycle"),
            TeamHandoffRule(from_role="memory_keeper", to_role="memory_keeper", reason="Self"),
        ),
    )
    res = validate_team_manifest(widened)
    assert res.valid is False
    joined = " | ".join(res.issues)
    assert "widens authority" in joined
    assert "domain" in joined
    assert "max_steps" in joined
    assert "self-handoff" in joined
    assert "cycle" in joined

    # Trailing newline rejected by \Z regex.
    with pytest.raises(Exception):
        TeamManifest(
            team_id="bad\n",
            roles=(default_team_manifest().roles[0],),
        )

    dynamic = TeamManifest(
        team_id="dyn_team",
        roles=(
            TeamRoleManifest(
                role_id="mcp_helper",
                preset_id="specialist.mcp",
                domain=TeamRoleDomain.RESEARCH,
                description="Dynamic rule preset",
                allowed_tools=("web_search",),
                max_steps=2,
            ),
        ),
    )
    dyn_res = validate_team_manifest(dynamic)
    assert dyn_res.valid is False
    assert any("dynamic rule preset" in i for i in dyn_res.issues)


@pytest.mark.asyncio
async def test_teams_api_auth_isolation_lineage_and_delegation_on(db, monkeypatch) -> None:
    # Unauthenticated and non-operator principals fail closed.
    unauth = TestClient(_make_app(None))
    assert unauth.get("/api/agent/teams/roster").status_code == 401
    assert unauth.post("/api/agent/teams/validate", json=default_team_manifest().model_dump(mode="json")).status_code == 401

    non_op = TestClient(_make_app(_make_operator("edge-1", "sess-e", principal_type=PrincipalType.SERVICE)))
    assert non_op.get("/api/agent/teams/roster").status_code == 401

    now = datetime.now(timezone.utc)
    async with get_session() as session:
        # Matches admit_job() in agent_turns.py (workflow_name/tool_name == job_kind, specialist in arguments_json).
        session.add(
            WorkflowRunState(
                run_identity="child-own-1",
                root_run_identity="root-1",
                parent_job_id="parent-1",
                workflow_name=CHILD_TURN_JOB_KIND,
                tool_name=CHILD_TURN_JOB_KIND,
                arguments_json=json.dumps({"specialist": "web_researcher", "preset_id": "specialist.web_researcher"}),
                status="succeeded",
                job_kind=CHILD_TURN_JOB_KIND,
                owner_principal_id="op-1",
                operator_session_id="sess-1",
                started_at=now,
            )
        )
        # Same principal, different session -> isolated.
        session.add(
            WorkflowRunState(
                run_identity="child-other-sess",
                root_run_identity="root-2",
                parent_job_id="parent-2",
                workflow_name=CHILD_TURN_JOB_KIND,
                tool_name=CHILD_TURN_JOB_KIND,
                status="succeeded",
                job_kind=CHILD_TURN_JOB_KIND,
                owner_principal_id="op-1",
                operator_session_id="sess-2",
                started_at=now,
            )
        )
        await session.commit()

    monkeypatch.setattr("src.runtime_plugins.profiles.delegation_enabled", lambda: True)
    monkeypatch.setattr(
        "src.agent.specialists.list_specialist_descriptors",
        lambda tools: [{"name": "mcp_notes", "description": "Notes MCP"}],
    )

    client = TestClient(_make_app(_make_operator("op-1", "sess-1")))
    resp = client.get("/api/agent/teams/roster")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    data = resp.json()
    assert data["delegation_enabled"] is True
    assert data["mcp_specialists"] == [{"name": "mcp_notes", "description": "Notes MCP"}]
    assert data["validation"]["valid"] is True
    assert data["max_children"] == 4
    assert [row["run_identity"] for row in data["lineage"]] == ["child-own-1"]
    assert data["lineage"][0]["specialist"] == "web_researcher"
    assert data["lineage"][0]["preset_id"] == "specialist.web_researcher"

    bad_payload = {
        "team_id": "try_widen",
        "roles": [
            {
                "role_id": "memory_keeper",
                "preset_id": "specialist.memory_keeper",
                "domain": "memory",
                "description": "Try widen",
                "allowed_tools": ["view_soul", "store_secret"],
                "max_steps": 2,
            }
        ],
    }
    val_resp = client.post("/api/agent/teams/validate", json=bad_payload)
    assert val_resp.status_code == 200
    assert val_resp.json()["valid"] is False


class _FakeCredential:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[ConnectorRequest] = []

    async def send(self, request: ConnectorRequest) -> ConnectorResponse:
        self.calls.append(request)
        return await self._handler(request)


@pytest.mark.asyncio
async def test_m365_manifest_and_mail_calendar_reads_and_security(fake_clock) -> None:  # noqa: F811
    manifest = load_m365_manifest()
    assert manifest.connector_id == "m365"
    assert set(manifest.egress) == {"login.microsoftonline.com", "graph.microsoft.com"}
    assert "offline_access" in manifest.auth_methods[0].scopes
    assert "User.Read" in manifest.auth_methods[0].scopes

    now = fake_clock.now(timezone.utc)
    recent_iso = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    old_iso = (now - timedelta(days=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
    offset_iso = (now + timedelta(hours=5)).astimezone(timezone(timedelta(hours=-5))).isoformat()
    long_folder_id = "A" * 160

    async def handler(request: ConnectorRequest) -> ConnectorResponse:
        parts = urlsplit(request.url)
        if parts.path == "/v1.0/me":
            return ConnectorResponse(status=200, body={"id": "user-acme"})
        if parts.path == f"/v1.0/me/mailFolders/{long_folder_id}/messages":
            return ConnectorResponse(
                status=200,
                body={
                    "value": [
                        {"id": "msg-1", "subject": "Status", "receivedDateTime": recent_iso, "bodyPreview": "All green"},
                        {"id": "msg-old", "subject": "Old", "receivedDateTime": old_iso, "bodyPreview": "Skip me"},
                        {"id": "msg-bad", "subject": "Bad", "receivedDateTime": "not-a-date", "bodyPreview": "Skip me"},
                        {"id": "msg\x00ctrl", "subject": "Ctrl", "receivedDateTime": recent_iso, "bodyPreview": "Skip me"},
                    ],
                    # Same-host out-of-folder nextLink must be ignored!
                    "@odata.nextLink": "https://graph.microsoft.com/v1.0/me/mailFolders/OtherFolder/messages?$skip=50",
                },
            )
        if parts.path == "/v1.0/me/calendars/primary/calendarView":
            assert request.headers.get("Prefer") == 'outlook.timezone="UTC"'
            return ConnectorResponse(
                status=200,
                body={
                    "value": [
                        {"id": "ev-neg-offset", "subject": "Offset event", "start": {"dateTime": offset_iso, "timeZone": "Eastern Standard Time"}},
                        {"id": "ev-local-naive", "subject": "Naive PST", "start": {"dateTime": "2026-12-20T10:00:00", "timeZone": "Pacific Standard Time"}},
                        {"id": "ev-old", "subject": "Old sync", "start": {"dateTime": old_iso, "timeZone": "UTC"}},
                    ]
                },
            )
        return ConnectorResponse(status=404, body={"error": "not_found"})

    provider = M365ConnectorProvider(manifest)
    cred = _FakeCredential(handler)
    mail_cap = next(c for c in manifest.capabilities if c.capability_id == "m365.mail.read")
    mail_req = ReadRequest(
        connection_id="conn-1",
        capability_id="m365.mail.read",
        grant_id="grant-1",
        expected_connection_revision=1,
        expected_grant_revision=1,
        selectors={"label": [long_folder_id], "how_far_back": 7},
        request_key="req-mail-1",
    )
    mail_ctx = ReadContext(
        connector_id="m365",
        capability_id="m365.mail.read",
        grant=SimpleNamespace(),  # type: ignore[arg-type]
        selectors={"label": [long_folder_id], "how_far_back": 7},
        credential=cred,  # type: ignore[arg-type]
    )
    mail_res = await provider.read(mail_ctx, mail_req)
    assert len(mail_res.items) == 1
    assert mail_res.items[0].provenance["tenant_id"] == "user-acme"
    assert mail_res.items[0].provenance["item_id"] == "msg-1"
    validate_items(mail_cap, mail_res.items, mail_ctx.selectors)
    assert all("OtherFolder" not in call.url for call in cred.calls)

    cal_cap = next(c for c in manifest.capabilities if c.capability_id == "m365.calendar.read")
    cal_req = ReadRequest(
        connection_id="conn-1",
        capability_id="m365.calendar.read",
        grant_id="grant-2",
        expected_connection_revision=1,
        expected_grant_revision=1,
        selectors={"calendar": ["primary"], "how_far_back": 7},
        request_key="req-cal-1",
    )
    cal_ctx = ReadContext(
        connector_id="m365",
        capability_id="m365.calendar.read",
        grant=SimpleNamespace(),  # type: ignore[arg-type]
        selectors={"calendar": ["primary"], "how_far_back": 7},
        credential=cred,  # type: ignore[arg-type]
    )
    cal_res = await provider.read(cal_ctx, cal_req)
    assert [i.provenance["item_id"] for i in cal_res.items] == ["ev-neg-offset"]
    validate_items(cal_cap, cal_res.items, cal_ctx.selectors)

    # Path traversal and empty selectors fail closed.
    for bad_label in (".", "..", "a/b", ""):
        bad_ctx = ReadContext(
            connector_id="m365",
            capability_id="m365.mail.read",
            grant=SimpleNamespace(),  # type: ignore[arg-type]
            selectors={"label": [bad_label], "how_far_back": 7},
            credential=cred,  # type: ignore[arg-type]
        )
        with pytest.raises(ConnectorRefused, match="connector_selectors_invalid"):
            await provider.read(bad_ctx, mail_req)

    unk_ctx = ReadContext(
        connector_id="m365",
        capability_id="m365.unknown",
        grant=SimpleNamespace(),  # type: ignore[arg-type]
        selectors={},
        credential=cred,  # type: ignore[arg-type]
    )
    with pytest.raises(ConnectorRefused, match="connector_capability_unknown"):
        await provider.read(
            unk_ctx,
            ReadRequest(
                connection_id="conn-1",
                capability_id="m365.unknown",
                grant_id="grant-3",
                expected_connection_revision=1,
                expected_grant_revision=1,
                selectors={},
                request_key="req-unk-1",
            ),
        )

    endpoints = m365_oauth_endpoints("http://127.0.0.1:8004/api/connectors/callback", client_id="app-123")
    assert endpoints.authorize_url.startswith("https://login.microsoftonline.com/")
    with pytest.raises(ConnectorRefused, match="connector_endpoint_invalid"):
        m365_oauth_endpoints("http://127.0.0.1:8004/api/connectors/callback", client_id="   ")
    assert M365_GRAPH_BASE == "https://graph.microsoft.com/v1.0"
