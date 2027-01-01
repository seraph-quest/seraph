"""Focused unit & API tests for #1835 Wave 2:
- research_dossier_daily_hour validation
- Per-owner dossier schedule grant opt-in / status / revoke API + scheduler iteration
- Deterministic zero-inference Morning Sovereign Brief (sections, redaction, tombstones, optional synthesis gate)
- Research Radar `repos` composite collector + governed Browser Lane snapshot hook
- Fake-green readiness truth negative tests
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
import pytest
from sqlmodel import select

from config.settings import Settings, settings
from src.api import proactive_research as readiness_api
from src.api.proactive_research import (
    BROWSER_COMPANION_CONNECTOR_REF,
    BROWSER_COMPANION_PACK_ID,
    DAILY_BRIEFING_JOB_ID,
    ProactiveResearchReadinessResponse,
    RESEARCH_DOSSIER_DAILY_JOB_ID,
    ReadinessState,
    SourceReadinessStatus,
)
from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.auth.service import AuthenticatedOperator, authenticate_token
from src.db.engine import get_session
from src.db.fact_models import MemoryFact
from src.db.models import (
    AuditEvent,
    ForgejoConnection,
    GitHubActivityItem,
    GitHubActivitySource,
    Goal,
    GoalStatus,
    GoogleServiceConnection,
    Memory,
    MemoryEntity,
    MemoryEntityType,
    MemoryStatus,
    MemoryTombstone,
    OperatorIdentity,
    OperatorSession,
    WorkBoardStatus,
    WorkBoardTask,
)
from src.scheduler.jobs.research_dossier_daily import (
    get_dossier_schedule_grant,
    register_dossier_schedule_grant,
    reset_dossier_schedule_grants,
    run_research_dossier_daily,
)
from src.security.trust_contract import PrincipalType, TrustPrincipal
from src.workflows.blueprint_engine import (
    BlueprintInstance,
    BlueprintTemplate,
    ChangePredicateKind,
    DeliveryPolicyKind,
    PredicateConfig,
    SignalAdapterKind,
)
from src.workflows.morning_brief import (
    BriefSectionKind,
    BriefSourceStatus,
    MorningBrief,
    MorningBriefSynthesisStatus,
    generate_morning_sovereign_brief,
)
from src.workflows.proactive_research import (
    INBOX_CAPTURE_DIGEST_TEMPLATE_ID,
    InboxCaptureRequest,
    InboxCaptureSource,
    InboxCaptureStore,
    build_and_persist_daily_dossier,
    build_research_blueprint_engine,
)
from src.workflows.research_source_collectors import (
    BrowserLaneSnapshotRequest,
    BrowserLaneSnapshotStatus,
    ResearchSourceCollector,
    ResearchSourceStatus,
    collect_browser_lane_snapshot,
)
from tests.support.application import serving_app

ORIGIN = "http://localhost:3001"
OP_A_TOKEN = "w2-1835-operator-a-token"
OP_B_TOKEN = "w2-1835-operator-b-token"


async def _seed_operator_session(
    *,
    token: str,
    session_id: str | None = None,
) -> tuple[dict[str, str], AuthenticatedOperator, str]:
    async with get_session() as db:
        identity = OperatorIdentity()
        db.add(identity)
        await db.flush()
        sess = OperatorSession(
            **({"id": session_id} if session_id is not None else {}),
            operator_identity_id=identity.id,
            token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
            idle_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
            absolute_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
        )
        db.add(sess)
        await db.flush()
        identity_id = str(identity.id)
    operator = await authenticate_token(token, touch=False)
    assert operator is not None
    return {settings.operator_auth_cookie_name: token}, operator, identity_id


@pytest.fixture
def _forbid_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("External network call forbidden in W2-1835 tests")

    monkeypatch.setattr("httpx.HTTPTransport.handle_request", _boom)
    monkeypatch.setattr("httpx.AsyncHTTPTransport.handle_async_request", _boom)


@pytest.fixture
async def auth_env(db, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _forbid_network: None):
    monkeypatch.setattr(settings, "operator_auth_secret", "w2-1835-auth-secret")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test,localhost,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN)
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    reset_dossier_schedule_grants()
    try:
        yield tmp_path
    finally:
        reset_dossier_schedule_grants()


# ── 1. Settings validation ───────────────────────────────────────────────────


def test_research_dossier_daily_hour_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SERAPH_SETTINGS_ENV_FILE", "")
    monkeypatch.delenv("RESEARCH_DOSSIER_DAILY_HOUR", raising=False)
    assert Settings().research_dossier_daily_hour == 8
    assert Settings(research_dossier_daily_hour=0).research_dossier_daily_hour == 0
    assert Settings(research_dossier_daily_hour=23).research_dossier_daily_hour == 23
    with pytest.raises(ValidationError):
        Settings(research_dossier_daily_hour=-1)
    with pytest.raises(ValidationError):
        Settings(research_dossier_daily_hour=24)


# ── 2. Per-owner dossier schedule grant API & scheduled runner ───────────────


async def test_dossier_schedule_grant_api_auth_validation_isolation_and_audit(auth_env: Path) -> None:
    cookies_a, op_a, _ = await _seed_operator_session(token=OP_A_TOKEN)
    cookies_b, op_b, _ = await _seed_operator_session(token=OP_B_TOKEN)
    app = serving_app()

    # Unauthenticated fails closed
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"Origin": ORIGIN}) as client:
        assert (await client.get("/api/proactive-research/dossier-schedule-grant")).status_code == 401
        assert (await client.post("/api/proactive-research/dossier-schedule-grant", json={})).status_code == 401
        assert (await client.delete("/api/proactive-research/dossier-schedule-grant")).status_code == 401

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"Origin": ORIGIN},
        cookies=cookies_a,
    ) as client_a:
        # Initially inactive
        status_init = await client_a.get("/api/proactive-research/dossier-schedule-grant")
        assert status_init.status_code == 200
        assert status_init.headers.get("cache-control") == "no-store"
        assert status_init.json()["active"] is False

        # Reject naive / past expires_at and unknown/empty connectors
        assert (
            await client_a.post(
                "/api/proactive-research/dossier-schedule-grant",
                json={"expires_at": "2099-01-01T00:00:00"},
            )
        ).status_code == 422
        assert (
            await client_a.post(
                "/api/proactive-research/dossier-schedule-grant",
                json={"expires_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat()},
            )
        ).status_code == 422
        assert (
            await client_a.post(
                "/api/proactive-research/dossier-schedule-grant",
                json={"allowed_connectors": []},
            )
        ).status_code == 422
        assert (
            await client_a.post(
                "/api/proactive-research/dossier-schedule-grant",
                json={"allowed_connectors": ["unknown_provider"]},
            )
        ).status_code == 422

        # Valid opt-in
        future = (datetime.now(UTC) + timedelta(days=2)).isoformat()
        opt_in = await client_a.post(
            "/api/proactive-research/dossier-schedule-grant",
            json={"allowed_connectors": ["github", "repos"], "expires_at": future},
        )
        assert opt_in.status_code == 200
        body = opt_in.json()
        assert body["active"] is True
        assert body["owner_principal_id"] == op_a.principal.principal_id
        assert body["allowed_connectors"] == ["github", "repos"]

    # Operator B cannot see or revoke Operator A's grant
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"Origin": ORIGIN},
        cookies=cookies_b,
    ) as client_b:
        status_b = await client_b.get("/api/proactive-research/dossier-schedule-grant")
        assert status_b.status_code == 200
        assert status_b.json()["active"] is False
        assert status_b.json()["owner_principal_id"] == op_b.principal.principal_id

        revoke_b = await client_b.delete("/api/proactive-research/dossier-schedule-grant")
        assert revoke_b.status_code == 200
        assert revoke_b.json()["revoked"] is False
        assert get_dossier_schedule_grant(op_a.principal.principal_id) is not None

    # Operator A revokes their own grant
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"Origin": ORIGIN},
        cookies=cookies_a,
    ) as client_a:
        revoke_a = await client_a.delete("/api/proactive-research/dossier-schedule-grant")
        assert revoke_a.status_code == 200
        assert revoke_a.json()["active"] is False
        assert revoke_a.json()["revoked"] is True

    # Audit events recorded
    async with get_session() as db:
        events = list(
            (
                await db.execute(
                    select(AuditEvent).where(
                        AuditEvent.event_type.in_(
                            ("dossier_schedule_grant_registered", "dossier_schedule_grant_revoked")
                        )
                    )
                )
            ).scalars()
        )
    event_types = {e.event_type for e in events}
    assert event_types == {"dossier_schedule_grant_registered", "dossier_schedule_grant_revoked"}


async def test_scheduled_dossier_runner_iterates_only_active_grants_never_none_owner(
    auth_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, op_active, _ = await _seed_operator_session(token=OP_A_TOKEN)
    _, op_expired, _ = await _seed_operator_session(token=OP_B_TOKEN)

    seen_owners: list[str] = []

    async def _stub_single_owner(**kwargs: Any) -> dict[str, Any]:
        owner = kwargs["owner_principal_id"]
        assert owner is not None and str(owner).strip() != ""
        seen_owners.append(str(owner))
        return {
            "status": "succeeded",
            "owner_principal_id": owner,
            "dossier_id": f"dossier-{owner}",
            "dossier_date": kwargs["effective_date"],
            "evaluated_instance_count": 1,
            "skipped_instance_count": 0,
            "failed_instance_count": 0,
            "changed_signal_count": 0,
            "action_card_count": 0,
            "materialized_draft_count": 0,
            "materialized_inbox_count": 0,
            "delegated_grant_used": True,
            "telegram_status": "skipped_not_paired",
            "telegram_reason": "unpaired",
            "allow_model_inference": False,
        }

    monkeypatch.setattr(
        "src.scheduler.jobs.research_dossier_daily._run_dossier_for_single_owner",
        _stub_single_owner,
    )

    # 1. Zero active grants -> skips fail-closed, never invokes runner
    service_principal = TrustPrincipal(
        principal_id="service:scheduler:research_dossier_daily",
        principal_type=PrincipalType.SERVICE,
        grants=(),
        job_id="scheduler:research_dossier_daily:test",
    )
    tokens = set_runtime_context(None, "high_risk", trust_principal=service_principal)
    try:
        skipped = await run_research_dossier_daily(workspace_dir=auth_env, dossier_date="2026-12-28")
        assert skipped["status"] == "skipped"
        assert skipped["reason"] == "no_active_dossier_schedule_grants"
        assert skipped["delegated_grant_used"] is False
        assert seen_owners == []

        # 2. One active + one expired grant -> runs ONLY active owner
        now = datetime.now(UTC)
        register_dossier_schedule_grant(
            owner_principal_id=op_active.principal.principal_id,
            operator_session_id=op_active.session_id,
            expires_at=now + timedelta(hours=4),
        )
        register_dossier_schedule_grant(
            owner_principal_id=op_expired.principal.principal_id,
            operator_session_id=op_expired.session_id,
            expires_at=now - timedelta(minutes=5),
        )

        res = await run_research_dossier_daily(workspace_dir=auth_env, dossier_date="2026-12-28")
        assert res["status"] == "succeeded"
        assert res["delegated_grant_used"] is True
        assert res["owner_principal_id"] == op_active.principal.principal_id
        assert seen_owners == [op_active.principal.principal_id]

        # 3. Explicit call for ungranted/expired owner skips fail-closed
        skipped_expired = await run_research_dossier_daily(
            workspace_dir=auth_env,
            dossier_date="2026-12-28",
            owner_principal_id=op_expired.principal.principal_id,
        )
        assert skipped_expired["status"] == "skipped"
        assert skipped_expired["reason"] == "no_active_dossier_schedule_grant"
        assert seen_owners == [op_active.principal.principal_id]
    finally:
        reset_runtime_context(tokens)


# ── 3. Deterministic zero-inference Morning Sovereign Brief ──────────────────


async def test_morning_sovereign_brief_zero_inference_sections_and_isolation(auth_env: Path) -> None:
    cookies_a, op_a, id_a = await _seed_operator_session(token=OP_A_TOKEN)
    _, op_b, _ = await _seed_operator_session(token=OP_B_TOKEN)
    now = datetime.now(UTC)

    async with get_session() as db:
        # Goals (A active, B active — only A should appear)
        db.add(
            Goal(
                title="Ship Sovereign Brief",
                description="Deterministic morning readout",
                status=GoalStatus.active.value,
                owner_principal_id=op_a.principal.principal_id,
                owner_session_id=op_a.session_id,
                updated_at=now,
            )
        )
        db.add(
            Goal(
                title="Other Operator Secret Goal",
                status=GoalStatus.active.value,
                owner_principal_id=op_b.principal.principal_id,
                owner_session_id=op_b.session_id,
                updated_at=now,
            )
        )
        # WorkBoard (A ready, A done, B ready)
        db.add(
            WorkBoardTask(
                owner_principal_id=op_a.principal.principal_id,
                owner_session_id=op_a.session_id,
                goal_id="goal-a",
                title="Wire grant endpoints",
                body="Verify owner scoping api_key=supersecret123",
                idempotency_key="task-a-1",
                status=WorkBoardStatus.ready,
            )
        )
        db.add(
            WorkBoardTask(
                owner_principal_id=op_a.principal.principal_id,
                owner_session_id=op_a.session_id,
                goal_id="goal-a",
                title="Already Completed Task",
                idempotency_key="task-a-done",
                status=WorkBoardStatus.done,
            )
        )
        db.add(
            WorkBoardTask(
                owner_principal_id=op_b.principal.principal_id,
                owner_session_id=op_b.session_id,
                goal_id="goal-b",
                title="Other Operator Task",
                idempotency_key="task-b-1",
                status=WorkBoardStatus.ready,
            )
        )
        # Entity Wiki fact + active memory + tombstoned memory
        entity = MemoryEntity(
            canonical_key="repo:seraph-quest/seraph",
            canonical_name="seraph-quest/seraph",
            entity_type=MemoryEntityType.project,
        )
        db.add(entity)
        await db.flush()
        db.add(
            MemoryFact(
                owner_identity_id=id_a,
                entity_id=entity.id,
                predicate="architecture",
                value_text="Local-first guardian cockpit",
                claim_key="repo:seraph:arch",
                status="active",
                origin_proposal_id="prop-1",
                updated_at=now,
            )
        )
        live_mem = Memory(
            content="Remember to check attestation token=ghp_secretvalue",
            summary="Check attestation",
            status=MemoryStatus.active,
            updated_at=now,
        )
        deleted_mem = Memory(
            content="Tombstoned memory must never surface",
            summary="Deleted secret",
            status=MemoryStatus.active,
            updated_at=now,
        )
        db.add(live_mem)
        db.add(deleted_mem)
        await db.flush()
        db.add(MemoryTombstone(memory_id=deleted_mem.id, actor="operator", reason="forget"))

    # Persisted dossier + inbox capture
    build_and_persist_daily_dossier(workspace_dir=auth_env, dossier_date="2026-12-28", title="Test Radar Dossier")
    InboxCaptureStore(workspace_dir=auth_env).append(
        InboxCaptureRequest(
            source=InboxCaptureSource.MANUAL,
            title="New Paper Note",
            content="Interesting local-first paper",
            url="https://arxiv.org/abs/2601.00001",
            tags=["radar"],
        )
    )

    def _forbid_synthesizer(_sections: Any, _date: str) -> tuple[str, str | None]:
        raise AssertionError("Synthesizer must NEVER be called when allow_model_inference=False")

    brief = await generate_morning_sovereign_brief(
        principal=op_a.principal,
        owner_identity_id=id_a,
        workspace_dir=auth_env,
        brief_date="2026-12-28",
        allow_model_inference=False,
        synthesis_consent_granted=True,
        synthesizer=_forbid_synthesizer,
    )
    assert brief.allow_model_inference is False
    assert brief.model_inference_invoked is False
    assert brief.synthesis.status is MorningBriefSynthesisStatus.DISABLED
    assert brief.synthesis.model_inference_called is False

    by_kind = {sec.kind: sec for sec in brief.sections}
    assert set(by_kind) == {
        BriefSectionKind.ACTIVE_GOALS,
        BriefSectionKind.WORK_BOARD,
        BriefSectionKind.MEMORY_UPDATES,
        BriefSectionKind.CONNECTOR_DELTAS,
        BriefSectionKind.RESEARCH_RADAR,
    }

    assert [i.title for i in by_kind[BriefSectionKind.ACTIVE_GOALS].items] == ["Ship Sovereign Brief"]
    assert [i.title for i in by_kind[BriefSectionKind.WORK_BOARD].items] == ["Wire grant endpoints"]
    assert "supersecret123" not in brief.markdown

    mem_titles = " ".join(i.title for i in by_kind[BriefSectionKind.MEMORY_UPDATES].items)
    assert "seraph-quest/seraph" in mem_titles
    assert "Tombstoned" not in brief.markdown
    assert "ghp_secretvalue" not in brief.markdown

    # Connectors are unconfigured (honest, never fake OK)
    assert by_kind[BriefSectionKind.CONNECTOR_DELTAS].status is BriefSourceStatus.UNCONFIGURED
    assert by_kind[BriefSectionKind.RESEARCH_RADAR].status is BriefSourceStatus.OK
    assert by_kind[BriefSectionKind.RESEARCH_RADAR].item_count == 2

    # API GET & POST checks
    app = serving_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"Origin": ORIGIN}) as client:
        assert (await client.get("/api/proactive-research/morning-brief")).status_code == 401
        assert (await client.post("/api/proactive-research/morning-brief", json={})).status_code == 401

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"Origin": ORIGIN},
        cookies=cookies_a,
    ) as client_a:
        get_resp = await client_a.get("/api/proactive-research/morning-brief?brief_date=2026-12-28")
        assert get_resp.status_code == 200
        assert get_resp.headers.get("cache-control") == "no-store"
        parsed = MorningBrief.model_validate(get_resp.json())
        assert parsed.model_inference_invoked is False

        post_resp = await client_a.post(
            "/api/proactive-research/morning-brief",
            json={"brief_date": "2026-12-28", "allow_model_inference": True, "synthesis_consent_granted": False},
        )
        assert post_resp.status_code == 200
        parsed_post = MorningBrief.model_validate(post_resp.json())
        assert parsed_post.synthesis.status is MorningBriefSynthesisStatus.SKIPPED_NO_CONSENT
        assert parsed_post.model_inference_invoked is False


async def test_morning_sovereign_brief_optional_synthesis_gating(auth_env: Path) -> None:
    _, op_a, id_a = await _seed_operator_session(token=OP_A_TOKEN)

    # Empty brief with consent + allow_model_inference -> SKIPPED_EMPTY
    called: list[str] = []

    async def _mock_synth(sections: Any, brief_date: str) -> tuple[str, str | None]:
        called.append(brief_date)
        return (f"Synthesized {len(sections)} sections", "mock-route-v1")

    empty_brief = await generate_morning_sovereign_brief(
        principal=op_a.principal,
        owner_identity_id=id_a,
        workspace_dir=auth_env,
        brief_date="2026-12-28",
        allow_model_inference=True,
        synthesis_consent_granted=True,
        synthesizer=_mock_synth,
    )
    assert empty_brief.synthesis.status is MorningBriefSynthesisStatus.SKIPPED_EMPTY
    assert empty_brief.model_inference_invoked is False
    assert called == []

    # Add one item so synthesis executes through injected boundary
    InboxCaptureStore(workspace_dir=auth_env).append(
        InboxCaptureRequest(source=InboxCaptureSource.MANUAL, title="Signal", content="Content")
    )
    no_consent = await generate_morning_sovereign_brief(
        principal=op_a.principal,
        owner_identity_id=id_a,
        workspace_dir=auth_env,
        brief_date="2026-12-28",
        allow_model_inference=True,
        synthesis_consent_granted=False,
        synthesizer=_mock_synth,
    )
    assert no_consent.synthesis.status is MorningBriefSynthesisStatus.SKIPPED_NO_CONSENT
    assert called == []

    ok_brief = await generate_morning_sovereign_brief(
        principal=op_a.principal,
        owner_identity_id=id_a,
        workspace_dir=auth_env,
        brief_date="2026-12-28",
        allow_model_inference=True,
        synthesis_consent_granted=True,
        synthesizer=_mock_synth,
    )
    assert ok_brief.synthesis.status is MorningBriefSynthesisStatus.SYNTHESIZED
    assert ok_brief.synthesis.route_id == "mock-route-v1"
    assert ok_brief.model_inference_invoked is True
    assert called == ["2026-12-28"]

    # Failing synthesizer reports DEGRADED honestly
    async def _boom_synth(_sections: Any, _brief_date: str) -> tuple[str, str | None]:
        raise RuntimeError("route_unavailable")

    degraded_brief = await generate_morning_sovereign_brief(
        principal=op_a.principal,
        owner_identity_id=id_a,
        workspace_dir=auth_env,
        brief_date="2026-12-28",
        allow_model_inference=True,
        synthesis_consent_granted=True,
        synthesizer=_boom_synth,
    )
    assert degraded_brief.synthesis.status is MorningBriefSynthesisStatus.DEGRADED
    assert degraded_brief.synthesis.model_inference_called is True


# ── 4. Research Radar `repos` collector & Browser Lane snapshot hook ─────────


async def test_repos_composite_collector_unconfigured_degraded_and_collected(auth_env: Path) -> None:
    _, op_a, id_a = await _seed_operator_session(token=OP_A_TOKEN)
    now = datetime.now(UTC)
    inst = BlueprintInstance(
        instance_id="radar-repos",
        template_id="tpl-repos",
        template_version="1.0.0",
        name="Repos Radar",
        enabled=True,
        input_values={"connector": "repos", "repos": ["seraph-quest/seraph"]},
        created_at=now.isoformat(),
        updated_at=now.isoformat(),
    )
    tpl = BlueprintTemplate(
        template_id="tpl-repos",
        version="1.0.0",
        name="Repos",
        description="Composite git radar",
        signal_adapter=SignalAdapterKind.CONNECTOR_READ,
        predicate=PredicateConfig(kind=ChangePredicateKind.HASH_DIFF),
        delivery_policy=DeliveryPolicyKind.ARTIFACT_ONLY,
    )
    collector = ResearchSourceCollector()

    tokens = set_runtime_context(op_a.session_id, "safe", trust_principal=op_a.principal)
    try:
        # 1. Unconfigured
        unconf = await collector.collect_async(inst, tpl)
        assert unconf.receipt.status is ResearchSourceStatus.UNCONFIGURED
        assert unconf.payload["items"] == []

        # 2. Stopped GitHub + unconsented Forgejo -> DEGRADED, zero fabricated items
        async with get_session() as db:
            gh = GitHubActivitySource(
                owner_identity_id=id_a,
                enabled_principal_id=op_a.principal.principal_id,
                owner_session_id=op_a.session_id,
                gh_entry_path="/usr/bin/gh",
                gh_install_prefix="/usr",
                state="stopped",
                scope_json="{}",
                scope_digest="abc",
                acknowledged_gh_ambient_login=True,
                identity_id=42,
                identity_login="alice",
            )
            db.add(gh)
            db.add(
                ForgejoConnection(
                    owner_principal_id=op_a.principal.principal_id,
                    owner_session_id=op_a.session_id,
                    state="active",
                    read_consent_granted_at=None,
                )
            )
        degraded = await collector.collect_async(inst, tpl)
        assert degraded.receipt.status is ResearchSourceStatus.DEGRADED
        assert "github:stopped" in degraded.receipt.detail
        assert "forgejo:read_consent_required" in degraded.receipt.detail
        assert degraded.payload["items"] == []

        # 3. Active GitHub with stored items (filters by repo slug)
        async with get_session() as db:
            gh_row = (
                await db.execute(select(GitHubActivitySource).where(GitHubActivitySource.owner_identity_id == id_a))
            ).scalars().one()
            gh_row.state = "active"
            db.add(gh_row)
            db.add(
                GitHubActivityItem(
                    owner_identity_id=id_a,
                    source_id=gh_row.id,
                    dedupe_key="pr:1835",
                    repository="seraph-quest/seraph",
                    repository_id=1,
                    kind="pull_request",
                    number=1835,
                    title="Morning Sovereign Brief",
                    html_url="https://github.com/seraph-quest/seraph/pull/1835",
                    occurred_at=now,
                    actor_id=42,
                    actor_login="alice",
                    content_digest="d1",
                    api_path="/repos/seraph-quest/seraph/pulls/1835",
                    first_run_id="r1",
                    last_run_id="r1",
                )
            )
            db.add(
                GitHubActivityItem(
                    owner_identity_id=id_a,
                    source_id=gh_row.id,
                    dedupe_key="pr:999",
                    repository="other/unrelated",
                    repository_id=2,
                    kind="pull_request",
                    number=999,
                    title="Filtered Out PR",
                    html_url="https://github.com/other/unrelated/pull/999",
                    occurred_at=now,
                    actor_id=42,
                    actor_login="alice",
                    content_digest="d2",
                    api_path="/repos/other/unrelated/pulls/999",
                    first_run_id="r1",
                    last_run_id="r1",
                )
            )
        collected = await collector.collect_async(inst, tpl)
        assert collected.receipt.status is ResearchSourceStatus.COLLECTED
        assert len(collected.payload["items"]) == 1
        assert collected.payload["items"][0]["repository"] == "seraph-quest/seraph"
    finally:
        reset_runtime_context(tokens)


async def test_repos_injected_reader_respects_allowed_connectors() -> None:
    now = datetime.now(UTC)
    inst = BlueprintInstance(
        instance_id="radar-repos-grant",
        template_id="tpl-repos",
        template_version="1.0.0",
        name="Repos",
        enabled=True,
        input_values={"connector": "repos", "repos": ["a/b"]},
        created_at=now.isoformat(),
        updated_at=now.isoformat(),
    )
    tpl = BlueprintTemplate(
        template_id="tpl-repos",
        version="1.0.0",
        name="Repos",
        description="test",
        signal_adapter=SignalAdapterKind.CONNECTOR_READ,
        predicate=PredicateConfig(kind=ChangePredicateKind.HASH_DIFF),
        delivery_policy=DeliveryPolicyKind.ARTIFACT_ONLY,
    )
    blocked_collector = ResearchSourceCollector(
        repo_reader=lambda _repos, _vals: [{"id": "1", "title": "PR"}],
        allowed_connectors=frozenset({"github"}),
    )
    blocked = await blocked_collector.collect_async(inst, tpl)
    assert blocked.receipt.status is ResearchSourceStatus.BLOCKED

    allowed_collector = ResearchSourceCollector(
        repo_reader=lambda repos, _vals: [{"id": "1", "title": f"PR in {repos[0]}"}],
        allowed_connectors=frozenset({"repos"}),
    )
    allowed = await allowed_collector.collect_async(inst, tpl)
    assert allowed.receipt.status is ResearchSourceStatus.COLLECTED
    assert allowed.payload["items"][0]["title"] == "PR in a/b"


async def test_browser_lane_snapshot_hook_gating_and_receipts() -> None:
    # Disabled by default
    res_disabled = await collect_browser_lane_snapshot(
        BrowserLaneSnapshotRequest(url="https://example.com/research")
    )
    assert res_disabled.receipt.status is BrowserLaneSnapshotStatus.DISABLED

    # Enabled without consent -> POLICY_BLOCKED
    res_no_consent = await collect_browser_lane_snapshot(
        BrowserLaneSnapshotRequest(url="https://example.com/research", enabled=True, consent_granted=False)
    )
    assert res_no_consent.receipt.status is BrowserLaneSnapshotStatus.POLICY_BLOCKED
    assert "consent" in res_no_consent.receipt.detail

    # Private / non-HTTPS URL -> POLICY_BLOCKED
    res_private = await collect_browser_lane_snapshot(
        BrowserLaneSnapshotRequest(url="http://127.0.0.1/secret", enabled=True, consent_granted=True),
        browser_snapshot_hook=lambda _url, _ctx: [{"title": "Should never run"}],
    )
    assert res_private.receipt.status is BrowserLaneSnapshotStatus.POLICY_BLOCKED

    # No hook configured -> UNCONFIGURED
    res_unconf = await collect_browser_lane_snapshot(
        BrowserLaneSnapshotRequest(url="https://example.com/research", enabled=True, consent_granted=True)
    )
    assert res_unconf.receipt.status is BrowserLaneSnapshotStatus.UNCONFIGURED

    # Mocked success -> COLLECTED
    res_ok = await collect_browser_lane_snapshot(
        BrowserLaneSnapshotRequest(url="https://example.com/research?token=secret", enabled=True, consent_granted=True),
        browser_snapshot_hook=lambda url, _ctx: [{"id": "s1", "title": "Snapshot", "url": url}],
    )
    assert res_ok.receipt.status is BrowserLaneSnapshotStatus.COLLECTED
    assert res_ok.receipt.item_count == 1
    assert "token=secret" not in res_ok.receipt.url

    # Mocked empty -> EMPTY
    res_empty = await collect_browser_lane_snapshot(
        BrowserLaneSnapshotRequest(url="https://example.com/empty", enabled=True, consent_granted=True),
        browser_snapshot_hook=lambda _url, _ctx: [],
    )
    assert res_empty.receipt.status is BrowserLaneSnapshotStatus.EMPTY

    # Mocked exception -> DEGRADED
    def _boom(_url: str, _ctx: Any) -> Any:
        raise RuntimeError("relay_timeout")

    res_err = await collect_browser_lane_snapshot(
        BrowserLaneSnapshotRequest(url="https://example.com/fail", enabled=True, consent_granted=True),
        browser_snapshot_hook=_boom,
    )
    assert res_err.receipt.status is BrowserLaneSnapshotStatus.DEGRADED


# ── 5. Fake-green readiness negative tests ───────────────────────────────────


async def test_readiness_never_reports_ready_for_unconsented_google_or_ungranted_daily_loop(
    auth_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cookies, op, id_a = await _seed_operator_session(token=OP_A_TOKEN)

    async with get_session() as db:
        # Active Gmail & Calendar connections WITHOUT read consent
        db.add(
            GoogleServiceConnection(
                owner_principal_id=op.principal.principal_id,
                owner_session_id=op.session_id,
                service="gmail_readonly",
                label="op@example.com",
                vault_secret_key="vault:gmail:no-consent",
                setup_idempotency_key="setup-gmail-nc",
                state="active",
            )
        )
        db.add(
            GoogleServiceConnection(
                owner_principal_id=op.principal.principal_id,
                owner_session_id=op.session_id,
                service="calendar_readonly",
                label="op@example.com",
                vault_secret_key="vault:cal:no-consent",
                setup_idempotency_key="setup-cal-nc",
                state="active",
            )
        )
        # Active GitHubActivitySource with revoked_at set -> NOT READY
        db.add(
            GitHubActivitySource(
                owner_identity_id=id_a,
                enabled_principal_id=op.principal.principal_id,
                owner_session_id=op.session_id,
                gh_entry_path="/usr/bin/gh",
                gh_install_prefix="/usr",
                state="active",
                revoked_at=datetime.now(UTC),
                scope_json="{}",
                scope_digest="abc",
                acknowledged_gh_ambient_login=True,
                identity_id=99,
                identity_login="revoked-user",
            )
        )

    # Enabled blueprint + active scheduler, but NO dossier schedule grant
    engine = build_research_blueprint_engine(workspace_dir=auth_env)
    engine.upsert_instance(
        instance_id="daily-inbox-no-grant",
        template_id=INBOX_CAPTURE_DIGEST_TEMPLATE_ID,
        name="Daily Inbox No Grant",
        input_values={"tags": ["research"]},
        enabled=True,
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
        headers={"Origin": ORIGIN},
        cookies=cookies,
    ) as client:
        resp = await client.get("/api/proactive-research/readiness")

    assert resp.status_code == 200
    parsed = ProactiveResearchReadinessResponse.model_validate(resp.json())
    assert parsed.overall_status is not ReadinessState.READY
    assert parsed.daily_loop.dossier_schedule_grant_active is False
    assert parsed.daily_loop.status is ReadinessState.NEEDS_SETUP
    assert parsed.daily_loop.source_status is SourceReadinessStatus.CONSENT_REQUIRED
    assert parsed.daily_loop.action_reason is not None

    by_id = {c.id: c for c in parsed.connectors}
    assert by_id["gmail"].status is ReadinessState.NEEDS_SETUP
    assert by_id["gmail"].source_status is SourceReadinessStatus.CONSENT_REQUIRED
    assert by_id["google_calendar"].status is ReadinessState.NEEDS_SETUP
    assert by_id["google_calendar"].source_status is SourceReadinessStatus.CONSENT_REQUIRED
    assert by_id["github"].status is not ReadinessState.READY
