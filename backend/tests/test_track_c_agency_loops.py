"""Focused deterministic tests for Batch 1 Track C (#1312, #1313, #1314, #1321, #1675, #1310, #1311, #1811, ADR-044)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import stat

from httpx import ASGITransport, AsyncClient
import pytest
from sqlmodel import select

from config.settings import settings
from src.api.local_drafts import (
    LocalDraftChannel,
    _legacy_owner_scope_digest,
    _owner_scope_digest,
    persist_local_draft_for_principal,
)
from src.api.proactive_research import (
    BrowserCompanionPackReadiness,
    ConnectorReadinessItem,
    PairedEdgeNodesReadiness,
    ProactiveDailyLoopReadiness,
    ReadinessState,
    _compute_overall_status,
)
from src.approval.grant_scopes import (
    LowRiskActionKind,
    reset_session_low_risk_grant_store,
    session_low_risk_grant_store,
)
from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.auth.service import AuthenticatedOperator
from src.db import engine as db_engine
from src.db.fact_models import MemoryFact
from src.db.models import (
    ConnectorConnection,
    ConnectorEvidence,
    ConnectorGrant,
    Goal,
    GuardianInboxDisposition,
    MemoryEntity,
    MemoryEntityType,
    OperatorIdentity,
    OperatorSession,
    WorkBoardTask,
)
from src.evolution.engine import (
    SkillDraftStatus,
    detect_repeated_tool_sequences,
    propose_skill_drafts_from_repeated_traces,
)
from src.goals.standing_contracts import (
    DeterministicExitGate,
    ExitGateKind,
    StandingGoalCreateRequest,
    StandingGoalStatus,
    StandingSubgoal,
    StandingSubgoalStatus,
    standing_goal_service,
)
from src.guardian.attention import AttentionSourceKind, build_attention_projection
from src.guardian.inbox import CONNECTOR_TRIAGE_SOURCE_KIND, apply_action, get_owned_item, list_owned_items
from src.memory.dreaming_promotion import (
    JudgmentClue,
    JudgmentClueKind,
    JudgmentRuleAction,
    JudgmentRuleEffect,
    draft_nightly_judgment_rules,
    evaluate_active_judgment_rules,
    list_judgment_rule_drafts,
    transition_judgment_rule_draft,
)
from src.memory.hybrid_retrieval import _search_facts_fts
from src.memory.snapshots import render_chat_guardian_prefix
from src.native_tools.loader import discover_tools
from src.native_tools.registry import TOOL_METADATA
from src.scheduler.jobs.connector_triage import load_owner_quiet_hours_policy
from src.scheduler.jobs.research_dossier_daily import (
    materialize_dossier_action_cards,
    register_dossier_schedule_grant,
    reset_dossier_schedule_grants,
    resolve_active_dossier_schedule_grant,
    revoke_dossier_schedule_grant,
)
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.tools.governed_write_tools import (
    GovernedDraftStore,
    draft_external_action_async,
    governed_draft_store,
    reset_governed_write_state,
)
from src.tools.local_low_risk_tools import append_local_note_async, create_local_draft_async
from src.tools.policy import get_tool_risk_level, is_tool_allowed
from src.tools.wiki_tools import wiki_get_page_async, wiki_search_async
from src.workflows.blueprint_engine import DeliveryPolicyKind
from src.workflows.proactive_research import (
    ActionCardKind,
    ActionCardRiskTier,
    DailyResearchDossier,
    DossierActionCard,
)
from src.workflows.research_source_collectors import (
    ResearchSourceStatus,
    _CONNECTOR_ALLOWED_READERS,
    _read_local_connectors_async,
)
from tests.support.clock import fake_clock, use_fake_clock  # noqa: F401 - fixture
from tests.support.network import deny_sockets  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("deny_sockets")


def _sha256(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


async def _seed_operator(
    *,
    principal_id: str,
    session_id: str,
    identity_id: str | None = None,
    now: datetime,
    grants: tuple[AuthorityGrant, ...] = (AuthorityGrant.INGRESS, AuthorityGrant.CAPABILITY_EXECUTE),
) -> AuthenticatedOperator:
    async with db_engine.get_session() as db:
        if identity_id is not None:
            existing_id = await db.get(OperatorIdentity, identity_id)
            if existing_id is None:
                db.add(OperatorIdentity(id=identity_id, created_at=now))
        existing_sess = await db.get(OperatorSession, session_id)
        if existing_sess is None:
            db.add(
                OperatorSession(
                    id=session_id,
                    token_hash=_sha256(f"tok:{session_id}"),
                    principal_id=principal_id,
                    operator_identity_id=identity_id,
                    created_at=now,
                    last_seen_at=now,
                    idle_expires_at=now + timedelta(hours=4),
                    absolute_expires_at=now + timedelta(days=1),
                )
            )
    principal = TrustPrincipal(
        principal_id=principal_id,
        principal_type=PrincipalType.OPERATOR,
        authenticated=True,
        revoked=False,
        grants=grants,
        session_id=session_id,
        operator_session_id=session_id,
    )
    return AuthenticatedOperator(
        session_id=session_id,
        principal=principal,
        idle_expires_at=now + timedelta(hours=4),
        absolute_expires_at=now + timedelta(days=1),
        operator_identity_id=identity_id,
    )


@pytest.fixture(autouse=True)
def _cleanup_track_c_state():
    reset_session_low_risk_grant_store()
    reset_governed_write_state()
    reset_dossier_schedule_grants()
    yield
    reset_session_low_risk_grant_store()
    reset_governed_write_state()
    reset_dossier_schedule_grants()


# ------------------------------------------------------------------ 1. Local drafts principal scoping + dir_fd O_NOFOLLOW


def test_local_draft_scope_digest_is_principal_scoped_and_legacy_fallback_differs(fake_clock) -> None:
    now = fake_clock.now(timezone.utc)
    op1 = AuthenticatedOperator(
        session_id="sess-a",
        principal=TrustPrincipal(principal_id="op-same", principal_type=PrincipalType.OPERATOR),
        idle_expires_at=now + timedelta(hours=1),
        absolute_expires_at=now + timedelta(hours=2),
    )
    op2 = AuthenticatedOperator(
        session_id="sess-b",
        principal=TrustPrincipal(principal_id="op-same", principal_type=PrincipalType.OPERATOR),
        idle_expires_at=now + timedelta(hours=1),
        absolute_expires_at=now + timedelta(hours=2),
    )
    assert _owner_scope_digest(op1) == _owner_scope_digest(op2)
    assert _legacy_owner_scope_digest(op1) != _owner_scope_digest(op1)
    assert _legacy_owner_scope_digest(op1) != _legacy_owner_scope_digest(op2)


@pytest.mark.asyncio
async def test_local_draft_symlink_refused_and_promote_creates_exact_digest_card(
    db, fake_clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path / "ws"))
    now = fake_clock.now(timezone.utc)
    op = await _seed_operator(principal_id="op-draft", session_id="sess-draft-1", now=now)
    record = persist_local_draft_for_principal(
        owner_principal_id="op-draft",
        target_channel=LocalDraftChannel.SLACK,
        recipient="C_ENG",
        body="Release is ready for review.",
    )
    assert record.auto_send is False
    assert record.sent is False

    # Symlink escape in artifacts/local-drafts fails closed.
    ws_evil = tmp_path / "ws-evil"
    outside = tmp_path / "outside"
    outside.mkdir()
    (ws_evil / "artifacts").mkdir(parents=True)
    (ws_evil / "artifacts" / "local-drafts").symlink_to(outside)
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        persist_local_draft_for_principal(
            owner_principal_id="op-draft",
            target_channel=LocalDraftChannel.NOTE,
            recipient="notes",
            body="blocked",
            workspace_dir=ws_evil,
        )
    assert exc.value.status_code == 500
    assert list(outside.iterdir()) == []

    # Promote route creates pending approval card (never auto-sends).
    from src.api.local_drafts import router as drafts_router
    from fastapi import FastAPI
    import src.api.local_drafts as local_drafts_mod

    monkeypatch.setattr(
        local_drafts_mod,
        "require_authenticated_operator",
        lambda _req, required_grant=None: op,
    )
    app = FastAPI()
    app.include_router(drafts_router, prefix="/api")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/drafts/local/{record.draft_id}/promote",
            json={"connector_id": "slack", "action_kind": "slack.message.post"},
        )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["promoted"] is True
    assert payload["auto_sent"] is False
    assert payload["provider_contact"] is False
    assert payload["approval_status"] == "pending"
    assert len(payload["action_approval_card"]["payload_digest"]) == 64


# ------------------------------------------------------------------ 2. Dreaming promotion identity scoping & rule evaluation


@pytest.mark.asyncio
async def test_judgment_rules_identity_scoped_across_sessions_and_evaluated(db, fake_clock) -> None:
    now = fake_clock.now(timezone.utc)
    await _seed_operator(principal_id="op-jr-1", session_id="sess-jr-1", identity_id="id-jr", now=now)
    await _seed_operator(principal_id="op-jr-2", session_id="sess-jr-2", identity_id="id-jr", now=now)
    await _seed_operator(principal_id="op-other", session_id="sess-other", identity_id="id-other", now=now)

    clues = [
        JudgmentClue(clue_id="c1", kind=JudgmentClueKind.TRIAGE_DISMISSAL, scope="triage:connector_triage:slack:c1", summary="noisy"),
        JudgmentClue(clue_id="c2", kind=JudgmentClueKind.TRIAGE_DISMISSAL, scope="triage:connector_triage:slack:c1", summary="still noisy"),
    ]
    drafts = await draft_nightly_judgment_rules(
        owner_session_id="sess-jr-1",
        owner_principal_id="op-jr-1",
        owner_identity_id="id-jr",
        extra_clues=clues,
    )
    assert len(drafts) == 1
    draft = drafts[0]

    # Visible from rotated session with the same identity, hidden from other identity.
    rotated_list = await list_judgment_rule_drafts(
        owner_session_id="sess-jr-2",
        owner_principal_id="op-jr-2",
        owner_identity_id="id-jr",
    )
    assert len(rotated_list) == 1
    other_list = await list_judgment_rule_drafts(
        owner_session_id="sess-other",
        owner_principal_id="op-other",
        owner_identity_id="id-other",
    )
    assert other_list == []

    # Accept from rotated session.
    await transition_judgment_rule_draft(
        owner_session_id="sess-jr-2",
        owner_principal_id="op-jr-2",
        owner_identity_id="id-jr",
        draft_id=draft["draft_id"],
        action=JudgmentRuleAction.ACCEPT,
        expected_revision=draft["revision"],
        expected_preview_digest=draft["preview_digest"],
    )

    suppressed = await evaluate_active_judgment_rules(
        owner_principal_id="op-jr-2",
        owner_session_id="sess-jr-2",
        owner_identity_id="id-jr",
        scope="triage:connector_triage:slack:c1",
        urgent=False,
    )
    assert suppressed.effect is JudgmentRuleEffect.SUPPRESS
    assert draft["draft_id"] in suppressed.matched_rule_ids

    urgent_allowed = await evaluate_active_judgment_rules(
        owner_principal_id="op-jr-2",
        owner_session_id="sess-jr-2",
        owner_identity_id="id-jr",
        scope="triage:connector_triage:slack:c1",
        urgent=True,
    )
    assert urgent_allowed.effect is JudgmentRuleEffect.ALLOW


# ------------------------------------------------------------------ 3. Connector triage inbox, attention & quiet hours


@pytest.mark.asyncio
async def test_connector_triage_inbox_actions_attention_and_quiet_hours(db, fake_clock) -> None:
    now = fake_clock.now(timezone.utc)
    op = await _seed_operator(principal_id="op-tri", session_id="sess-tri", identity_id="id-tri", now=now)

    # Stored quiet hours override default 22:00-08:00.
    custom_policy = load_owner_quiet_hours_policy(
        owner_principal_id="op-tri",
        owner_session_id="sess-tri",
        stored_quiet_hours=(21, 7),
        timezone_name="America/New_York",
    )
    assert (custom_policy.start_hour, custom_policy.end_hour, custom_policy.timezone_name) == (21, 7, "America/New_York")
    default_policy = load_owner_quiet_hours_policy(owner_principal_id="op-tri", owner_session_id="sess-tri")
    assert (default_policy.start_hour, default_policy.end_hour) == (22, 8)

    async with db_engine.get_session() as s:
        disp = GuardianInboxDisposition(
            owner_principal_id="op-tri",
            owner_session_id="sess-tri",
            source_kind=CONNECTOR_TRIAGE_SOURCE_KIND,
            source_id="connector-triage:slack:conn-1:slack.messages.read:" + _sha256("ev-1"),
            source_digest=_sha256("ev-1"),
            goal_id="",
            goal_revision=1,
            watch_id="slack:conn-1",
            plan_revision=1,
            state="pending",
            revision=1,
            expires_at=now + timedelta(days=3),
            created_at=now,
            updated_at=now,
        )
        s.add(disp)
        await s.flush()
        item_id = disp.id

    listed = await list_owned_items(
        owner_principal_id="op-tri",
        owner_session_id="sess-tri",
        operator=op,
    )
    triage_items = [i for i in listed["items"] if i["source_kind"] == CONNECTOR_TRIAGE_SOURCE_KIND]
    assert len(triage_items) == 1
    assert triage_items[0]["outcome"] == "tell_now"
    assert triage_items[0]["allowed_actions"] == ["snooze", "dismiss"]

    detail = await get_owned_item(
        owner_principal_id="op-tri",
        owner_session_id="sess-tri",
        item_id=item_id,
        operator=op,
    )
    assert detail["id"] == item_id

    attention = await build_attention_projection(operator=op)
    att_triage = [i for i in attention["items"] if i["source_kind"] == AttentionSourceKind.CONNECTOR_TRIAGE.value]
    assert len(att_triage) == 1
    assert att_triage[0]["outcome"] == "tell_now"
    assert att_triage[0]["outcome_reason"] == "connector_triage_pending"

    snoozed = await apply_action(
        owner_principal_id="op-tri",
        owner_session_id="sess-tri",
        item_id=item_id,
        action="snooze",
        expected_revision=1,
        idempotency_key="tri-snooze-1",
        until=now + timedelta(hours=2),
    )
    assert snoozed["state"] == "snoozed"

    dismissed = await apply_action(
        owner_principal_id="op-tri",
        owner_session_id="sess-tri",
        item_id=item_id,
        action="dismiss",
        expected_revision=2,
        idempotency_key="tri-dismiss-1",
    )
    assert dismissed["state"] == "dismissed"


# ------------------------------------------------------------------ 4. Readiness decoupling, Slack/M365 collectors & dossier grant seam


@pytest.mark.asyncio
async def test_readiness_decoupled_and_dossier_grant_and_materialization(
    db, fake_clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    overall = _compute_overall_status(
        edge=PairedEdgeNodesReadiness(
            status=ReadinessState.NEEDS_SETUP,
            paired_node_count=0,
            online_node_count=0,
            browser_relay_ready=False,
            detail="none",
        ),
        pack=BrowserCompanionPackReadiness(
            status=ReadinessState.NEEDS_SETUP,
            catalog_available=True,
            installed=False,
            enabled=False,
            detail="none",
        ),
        connectors=[
            ConnectorReadinessItem(id="github", label="GitHub", status=ReadinessState.READY, detail="ready"),
        ],
        daily_loop=ProactiveDailyLoopReadiness(
            status=ReadinessState.READY,
            configured_instance_count=1,
            enabled_instance_count=1,
            dossier_scheduler_ready=True,
            morning_briefing_scheduler_ready=True,
            detail="ready",
        ),
    )
    assert overall is ReadinessState.READY
    assert {"slack", "m365"} <= _CONNECTOR_ALLOWED_READERS

    now = fake_clock.now(timezone.utc)
    op = await _seed_operator(principal_id="op-dos", session_id="sess-dos", now=now)

    # Disabled Slack collector reports unconfigured honestly.
    monkeypatch.setattr(settings, "slack_connector_enabled", False)
    tokens = set_runtime_context("sess-dos", "safe", trust_principal=op.principal)
    try:
        status_off, items_off, reason_off = await _read_local_connectors_async("slack", {})
        assert status_off is ResearchSourceStatus.UNCONFIGURED
        assert items_off == []
        assert reason_off == "slack_connector_disabled"
    finally:
        reset_runtime_context(tokens)

    # Delegated read-only grant resolves only while session is live and grant not revoked.
    assert await resolve_active_dossier_schedule_grant(now) is None
    register_dossier_schedule_grant(
        owner_principal_id="op-dos",
        operator_session_id="sess-dos",
        expires_at=now + timedelta(hours=1),
    )
    resolved = await resolve_active_dossier_schedule_grant(now, owner_principal_id="op-dos")
    assert resolved is not None
    assert resolved.to_read_only_principal().grants == ()
    assert revoke_dossier_schedule_grant("op-dos") is True
    assert await resolve_active_dossier_schedule_grant(now, owner_principal_id="op-dos") is None

    # Idempotent DossierActionCard materialization into local drafts + inbox dispositions.
    dossier = DailyResearchDossier(
        dossier_id="dossier-2026-12-27",
        dossier_date="2026-12-27",
        generated_at=now.isoformat(),
        title="Daily Research Dossier 2026-12-27",
        push_summary="1 changed signal across watched sources.",
        blueprint_receipt_count=1,
        inbox_capture_count=0,
        changed_signal_count=1,
        action_cards=[
            DossierActionCard(
                card_id="card-1",
                kind=ActionCardKind.LOCAL_UNSENT_DRAFT,
                risk_tier=ActionCardRiskTier.SESSION_LOW_RISK,
                title="Draft follow-up note",
                summary="Summarize changes from watched source.",
                delivery_policy=DeliveryPolicyKind.SESSION_LOW_RISK_DRAFT,
                requires_exact_digest_approval=False,
                source_ref="github:seraph/seraph",
            )
        ],
    )
    d1, i1 = await materialize_dossier_action_cards(
        dossier,
        owner_principal_id="op-dos",
        owner_session_id="sess-dos",
        workspace_dir=tmp_path / "ws-dos",
        now=now,
    )
    d2, i2 = await materialize_dossier_action_cards(
        dossier,
        owner_principal_id="op-dos",
        owner_session_id="sess-dos",
        workspace_dir=tmp_path / "ws-dos",
        now=now,
    )
    assert (d1, i1) == (1, 1)
    assert (d2, i2) == (0, 0)


# ------------------------------------------------------------------ 5. Standing goal change-awareness & auto-enqueue


@pytest.mark.asyncio
async def test_standing_goal_passive_poll_does_not_exhaust_and_enqueues_bounded_subgoal(
    db, fake_clock, tmp_path: Path
) -> None:
    now = fake_clock.now(timezone.utc)
    op = await _seed_operator(principal_id="op-sg", session_id="sess-sg", now=now)
    async with db_engine.get_session() as s:
        s.add(
            Goal(
                id="goal-sg-1",
                title="Ship release",
                owner_principal_id="op-sg",
                owner_session_id="sess-sg",
            )
        )

    contract = await standing_goal_service.create_contract(
        operator=op,
        request=StandingGoalCreateRequest(
            goal_id="goal-sg-1",
            title="Check artifact",
            subgoals=(
                StandingSubgoal(subgoal_id="sub-1", title="Draft release note"),
                StandingSubgoal(subgoal_id="sub-2", title="Verify checksum"),
            ),
            exit_gates=(
                DeterministicExitGate(
                    gate_id="g-art",
                    kind=ExitGateKind.FILE_EXISTS,
                    relative_path="release.txt",
                ),
            ),
            max_iterations=2,
            max_wall_clock_seconds=3600,
            auto_enqueue_subgoals=True,
            max_tasks_per_day=1,
        ),
    )

    # First passive poll records last_observed_gate_digest and increments iteration to 1.
    await standing_goal_service.evaluate_due_contracts(now=now, workspace_root=tmp_path)
    c1 = await standing_goal_service.get_contract(operator=op, contract_id=contract.contract_id)
    assert c1.iteration_count == 1
    assert c1.last_observed_gate_digest is not None
    assert c1.status is StandingGoalStatus.ACTIVE
    assert c1.subgoals[0].status is StandingSubgoalStatus.IN_PROGRESS
    assert c1.subgoals[0].linked_task_id is not None

    # Subsequent unchanged passive polls MUST NOT exhaust iteration budget or exceed max_tasks_per_day.
    await standing_goal_service.evaluate_due_contracts(now=now, workspace_root=tmp_path)
    await standing_goal_service.evaluate_due_contracts(now=now, workspace_root=tmp_path)
    c2 = await standing_goal_service.get_contract(operator=op, contract_id=contract.contract_id)
    assert c2.iteration_count == 1
    assert c2.status is StandingGoalStatus.ACTIVE

    async with db_engine.get_session() as s:
        tasks = (
            await s.execute(
                select(WorkBoardTask).where(
                    WorkBoardTask.owner_principal_id == "op-sg",
                    WorkBoardTask.idempotency_scope == f"standing-goal:{contract.contract_id}",
                )
            )
        ).scalars().all()
    assert len(tasks) == 1


# ------------------------------------------------------------------ 6. Low-risk tools, balanced write bus & durable GovernedDraftStore


@pytest.mark.asyncio
async def test_low_risk_tools_and_balanced_write_bus_persistence(
    db, fake_clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws_dir = tmp_path / "ws-tools"
    vault_root = tmp_path / "notes"
    vault_root.mkdir()
    monkeypatch.setattr(settings, "workspace_dir", str(ws_dir))
    monkeypatch.setattr(settings, "note_vault_root", "")

    discovered = {t.name for t in discover_tools()}
    assert {"create_local_draft", "append_local_note", "wiki_search", "wiki_get_page", "propose_skill_draft_from_trace"} <= discovered
    assert is_tool_allowed("execute_approved_action", "balanced") is True
    assert get_tool_risk_level("execute_approved_action") == "high"

    now = fake_clock.now(timezone.utc)
    op = await _seed_operator(principal_id="op-lr", session_id="sess-lr", now=now)
    tokens = set_runtime_context("sess-lr", "balanced", trust_principal=op.principal)
    try:
        # append_local_note fails closed when note_vault_root is unset.
        unset_res = json.loads(await append_local_note_async("daily.md", "hello\n"))
        assert unset_res["status"] == "refused"
        assert unset_res["reason"] == "note_vault_root_not_configured"

        # Enable note_vault_root and grant SESSION_LOW_RISK.
        monkeypatch.setattr(settings, "note_vault_root", str(vault_root))
        session_low_risk_grant_store.grant_session(
            owner_principal_id="op-lr",
            operator_session_id="sess-lr",
            allowed_actions=[LowRiskActionKind.LOCAL_UNSENT_DRAFT, LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND],
            explicit_operator_opt_in=True,
            note_vault_root=vault_root,
        )

        # Reject disallowed extension.
        bad_ext = json.loads(await append_local_note_async("script.py", "print(1)\n"))
        assert bad_ext["status"] == "refused"
        assert bad_ext["reason"] == "note_extension_not_allowed"

        # Reject symlink escape.
        outside_file = tmp_path / "outside.md"
        outside_file.write_text("orig\n", encoding="utf-8")
        (vault_root / "escape.md").symlink_to(outside_file)
        sym_res = json.loads(await append_local_note_async("escape.md", "pwned\n"))
        assert sym_res["status"] == "refused"

        # Valid append + draft succeed.
        ok_note = json.loads(await append_local_note_async("journal.md", "entry\n"))
        assert ok_note["status"] == "ok"
        assert (vault_root / "journal.md").read_text(encoding="utf-8") == "entry\n"

        ok_draft = json.loads(await create_local_draft_async("note", "self", "remember this"))
        assert ok_draft["status"] == "ok"
        assert ok_draft["auto_send"] is False

        # Durable GovernedDraftStore survives simulated restart.
        staged_res = json.loads(
            await draft_external_action_async(
                connector_id="slack",
                action_kind="slack.message.post",
                payload_json='{"channel":"C_PERSIST","text":"hello restart"}',
                idempotency_key="restart-key-1",
            )
        )
        assert staged_res["status"] == "ok"
        approval_id = staged_res["action_approval_card"]["approval_id"]

        fresh_store = GovernedDraftStore()
        reloaded = fresh_store.get("op-lr", "sess-lr", approval_id)
        assert reloaded is not None
        assert reloaded.card.payload_digest == staged_res["action_approval_card"]["payload_digest"]
        assert fresh_store.pop("op-lr", "sess-lr", approval_id) is not None
        assert GovernedDraftStore().get("op-lr", "sess-lr", approval_id) is None
    finally:
        reset_runtime_context(tokens)


# ------------------------------------------------------------------ 7. Entity Wiki isolation, wiki tools, snapshots & repeated-trace skill detector


@pytest.mark.asyncio
async def test_wiki_isolation_tools_snapshot_and_repeated_trace_detector(
    db, fake_clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path / "ws-wiki"))
    now = fake_clock.now(timezone.utc)
    op1 = await _seed_operator(principal_id="op-w1", session_id="sess-w1", identity_id="id-w1", now=now)

    async with db_engine.get_session() as s:
        s.add(
            MemoryEntity(
                id="ent-shared-1",
                entity_type=MemoryEntityType.person,
                canonical_key="shared-person",
                canonical_name="SECRET_OTHER_OWNER_NAME",
            )
        )
        await s.flush()
        s.add(
            MemoryFact(
                fact_id="fact-w1",
                owner_identity_id="id-w1",
                entity_id="ent-shared-1",
                predicate="role",
                value_text="staff architect",
                claim_key=_sha256("id-w1:ent-shared-1:role"),
                origin_proposal_id="prop-1",
                status="active",
                revision=1,
            )
        )

    # Snapshot prefix includes owner fact without shared MemoryEntity.canonical_name.
    prefix_text, _hash, _rev = await render_chat_guardian_prefix(
        soul_context="## Identity\nTest\n",
        owner_identity_id="id-w1",
    )
    assert "staff architect" in prefix_text
    assert "SECRET_OTHER_OWNER_NAME" not in prefix_text

    # Direct FTS5 query must not match shared MemoryEntity.canonical_name either.
    async with db_engine.get_session() as s:
        assert await _search_facts_fts(
            s,
            owner_identity_id="id-w1",
            terms=("secret_other_owner_name",),
            limit=5,
        ) == []

    tokens = set_runtime_context("sess-w1", "balanced", trust_principal=op1.principal)
    try:
        search_res = json.loads(await wiki_search_async(query="staff"))
        assert search_res["status"] == "ok"
        assert "SECRET_OTHER_OWNER_NAME" not in json.dumps(search_res)
        page_res = json.loads(await wiki_get_page_async(entity_id="ent-shared-1"))
        assert page_res["status"] == "ok"
        assert "SECRET_OTHER_OWNER_NAME" not in json.dumps(page_res)

        # Repeated >=3-tool sequence detector across >=2 completed traces.
        traces = [
            {
                "trace_id": "trace-a",
                "status": "completed",
                "steps": [
                    {"tool_name": "read_file"},
                    {"tool_name": "wiki_search"},
                    {"tool_name": "create_local_draft"},
                ],
            },
            {
                "trace_id": "trace-b",
                "status": "completed",
                "steps": [
                    {"tool_name": "read_file"},
                    {"tool_name": "wiki_search"},
                    {"tool_name": "create_local_draft"},
                ],
            },
            {
                "trace_id": "trace-c",
                "status": "failed",
                "steps": [
                    {"tool_name": "read_file"},
                    {"tool_name": "wiki_search"},
                    {"tool_name": "create_local_draft"},
                ],
            },
        ]
        detected = detect_repeated_tool_sequences(traces)
        assert len(detected) == 1
        assert detected[0].tool_sequence == ("read_file", "wiki_search", "create_local_draft")
        assert detected[0].trace_ids == ("trace-a", "trace-b")

        drafts = propose_skill_drafts_from_repeated_traces(traces, persist=False)
        assert len(drafts) == 1
        assert drafts[0]["status"] == SkillDraftStatus.PENDING_REVIEW.value
    finally:
        reset_runtime_context(tokens)


# ------------------------------------------------------------------ 8. Pro review regression tests (High #1-#4, Medium #5-#10, Low #11-#13)


@pytest.mark.asyncio
async def test_pro_review_regressions_security_and_contracts(
    db, fake_clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.api.local_drafts import _default_promote_payload, router as drafts_router
    from src.approval.grant_scopes import GrantScope, WriteRiskTier
    from src.connectors.write_contract import (
        ActionApprovalCard,
        ConnectorWriteActionKind,
        get_write_contract,
    )
    from src.db.models import AuditEvent
    from src.guardian.inbox import InboxError
    from src.native_tools.registry import TOOL_METADATA
    from src.tools.governed_write_tools import StagedGovernedDraft
    from src.tools.policy import get_tool_risk_level
    from src.workflows.blueprint_engine import (
        BlueprintInstance,
        BlueprintTemplate,
        ChangePredicateKind,
        PredicateConfig,
        SignalAdapterKind,
    )
    from src.workflows.research_source_collectors import ResearchSourceCollector

    ws = tmp_path / "ws-reg"
    vault_root = tmp_path / "notes-reg"
    vault_root.mkdir()
    monkeypatch.setattr(settings, "workspace_dir", str(ws))
    monkeypatch.setattr(settings, "note_vault_root", str(vault_root))

    now = fake_clock.now(timezone.utc)
    op = await _seed_operator(principal_id="op-reg-1", session_id="sess-reg-1", identity_id="id-reg-1", now=now)
    op_exp = await _seed_operator(principal_id="op-reg-exp", session_id="sess-reg-exp", identity_id="id-reg-exp", now=now)

    # HIGH #1 & #2: No cross-owner grant fallback & expired session refusal.
    register_dossier_schedule_grant(
        owner_principal_id="op-reg-1",
        operator_session_id="sess-reg-1",
        expires_at=now + timedelta(hours=1),
        allowed_connectors=frozenset({"github"}),
    )
    assert await resolve_active_dossier_schedule_grant(now, owner_principal_id=None) is None
    assert await resolve_active_dossier_schedule_grant(now, owner_principal_id="op-other") is None
    assert await resolve_active_dossier_schedule_grant(now, owner_principal_id="op-reg-1") is not None

    async with db_engine.get_session() as s:
        sess_exp = await s.get(OperatorSession, "sess-reg-exp")
        assert sess_exp is not None
        sess_exp.idle_expires_at = now - timedelta(seconds=1)
        s.add(sess_exp)
    register_dossier_schedule_grant(
        owner_principal_id="op-reg-exp",
        operator_session_id="sess-reg-exp",
        expires_at=now + timedelta(hours=1),
    )
    assert await resolve_active_dossier_schedule_grant(now, owner_principal_id="op-reg-exp") is None

    # HIGH #2b: allowed_connectors enforced in ResearchSourceCollector.
    collector = ResearchSourceCollector(allowed_connectors=frozenset({"github"}))
    inst = BlueprintInstance(
        instance_id="bp-slack-1",
        template_id="tpl-conn",
        template_version="1.0.0",
        name="Slack Watch",
        enabled=True,
        input_values={"connector": "slack"},
        created_at=now.isoformat(),
        updated_at=now.isoformat(),
    )
    tpl = BlueprintTemplate(
        template_id="tpl-conn",
        version="1.0.0",
        name="Connector Watch",
        description="test",
        signal_adapter=SignalAdapterKind.CONNECTOR_READ,
        predicate=PredicateConfig(kind=ChangePredicateKind.HASH_DIFF),
        delivery_policy=DeliveryPolicyKind.ARTIFACT_ONLY,
    )
    collected = await collector.collect_async(inst, tpl)
    assert collected.receipt.status is ResearchSourceStatus.BLOCKED
    assert "connector_not_in_delegated_grant" in collected.receipt.detail

    # HIGH #3: omitted owner_identity_id fails closed for identity-owned drafts.
    clues = [
        JudgmentClue(clue_id="rc1", kind=JudgmentClueKind.TRIAGE_DISMISSAL, scope="triage:connector_triage:slack:c9", summary="x"),
        JudgmentClue(clue_id="rc2", kind=JudgmentClueKind.TRIAGE_DISMISSAL, scope="triage:connector_triage:slack:c9", summary="y"),
    ]
    drafts = await draft_nightly_judgment_rules(
        owner_session_id="sess-reg-1",
        owner_principal_id="op-reg-1",
        owner_identity_id="id-reg-1",
        extra_clues=clues,
    )
    assert len(drafts) == 1
    assert await list_judgment_rule_drafts(owner_session_id="sess-reg-1", owner_principal_id="op-reg-1", owner_identity_id=None) == []
    assert len(await list_judgment_rule_drafts(owner_session_id="sess-reg-1", owner_principal_id="op-reg-1", owner_identity_id="id-reg-1")) == 1

    # MEDIUM #7: approval_required and approval:* scopes are never suppressed.
    await transition_judgment_rule_draft(
        owner_session_id="sess-reg-1",
        owner_principal_id="op-reg-1",
        owner_identity_id="id-reg-1",
        draft_id=drafts[0]["draft_id"],
        action=JudgmentRuleAction.ACCEPT,
        expected_revision=drafts[0]["revision"],
        expected_preview_digest=drafts[0]["preview_digest"],
    )
    assert (
        await evaluate_active_judgment_rules(
            owner_principal_id="op-reg-1",
            owner_identity_id="id-reg-1",
            scope="triage:connector_triage:slack:c9",
            approval_required=True,
        )
    ).effect is JudgmentRuleEffect.ALLOW
    assert (
        await evaluate_active_judgment_rules(
            owner_principal_id="op-reg-1",
            owner_identity_id="id-reg-1",
            scope="approval:execute_approved_action",
        )
    ).effect is JudgmentRuleEffect.ALLOW

    # HIGH #4 & MEDIUM #7b: accept_followup returns 422 without goal; read-time caps at deprioritize (not stay_silent).
    async with db_engine.get_session() as s:
        disp = GuardianInboxDisposition(
            owner_principal_id="op-reg-1",
            owner_session_id="sess-reg-1",
            source_kind=CONNECTOR_TRIAGE_SOURCE_KIND,
            source_id="connector-triage:slack:c9:slack.messages.read:" + _sha256("ev-reg"),
            source_digest=_sha256("ev-reg"),
            goal_id="",
            goal_revision=1,
            watch_id="slack:c9",
            plan_revision=1,
            state="pending",
            revision=1,
            expires_at=now + timedelta(days=2),
            created_at=now,
            updated_at=now,
        )
        s.add(disp)
        await s.flush()
        disp_id = disp.id

    with pytest.raises(InboxError) as exc:
        await apply_action(
            owner_principal_id="op-reg-1",
            owner_session_id="sess-reg-1",
            item_id=disp_id,
            action="accept_followup",
            expected_revision=1,
            idempotency_key="acc-no-goal",
        )
    assert exc.value.code == "goal_required_for_followup"
    assert exc.value.status_code == 422

    detail = await get_owned_item(
        owner_principal_id="op-reg-1",
        owner_session_id="sess-reg-1",
        item_id=disp_id,
        operator=op,
    )
    assert detail["judgment_rule_effect"] == "deprioritize"
    assert detail["outcome"] == "follow_up"
    assert "accept_followup" not in detail["allowed_actions"]

    # MEDIUM #5: promotion payload contracts + AuditEvent.
    draft_rec = persist_local_draft_for_principal(
        owner_principal_id="op-reg-1",
        target_channel=LocalDraftChannel.EMAIL,
        recipient="inbox",
        subject="Status",
        body="All green.",
    )
    assert draft_rec is not None
    m365_payload = _default_promote_payload(draft_rec, connector_id="m365", action_kind="m365.mail.send")
    assert m365_payload is not None
    assert m365_payload["label"] == "SentItems"
    assert m365_payload["conversation"] == draft_rec.recipient
    assert m365_payload["subject"] == "Status"
    assert m365_payload["body"] == "All green."
    assert _default_promote_payload(draft_rec, connector_id="slack", action_kind="slack.message.reply") is None
    assert _default_promote_payload(draft_rec, connector_id="gmail", action_kind="gmail.reply.send") is None

    import src.api.local_drafts as local_drafts_mod
    from fastapi import FastAPI

    slack_draft = persist_local_draft_for_principal(
        owner_principal_id="op-reg-1",
        target_channel=LocalDraftChannel.SLACK,
        recipient="C_REG",
        body="Deploy done.",
    )
    assert slack_draft is not None
    monkeypatch.setattr(local_drafts_mod, "require_authenticated_operator", lambda _req, required_grant=None: op)
    app = FastAPI()
    app.include_router(drafts_router, prefix="/api")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        prom_resp = await client.post(
            f"/api/drafts/local/{slack_draft.draft_id}/promote",
            json={"connector_id": "slack", "action_kind": "slack.message.post"},
        )
    assert prom_resp.status_code == 200, prom_resp.text
    async with db_engine.get_session() as s:
        audit_ev = (
            await s.execute(
                select(AuditEvent).where(AuditEvent.event_type == "local_draft_promoted")
            )
        ).scalars().first()
    assert audit_ev is not None
    audit_details = json.loads(audit_ev.details_json)
    assert audit_details["draft_id"] == slack_draft.draft_id
    assert audit_details["approval_id"] == prom_resp.json()["action_approval_card"]["approval_id"]

    # MEDIUM #6: GovernedDraftStore refuses writing secret literals to disk.
    secret_draft = StagedGovernedDraft(
        owner_principal_id="op-reg-1",
        operator_session_id="sess-reg-1",
        approval_id="appr-secret-1",
        job_id="job-secret-1",
        contract=get_write_contract("slack", ConnectorWriteActionKind.SLACK_POST_MESSAGE.value),
        card=ActionApprovalCard(
            card_id="card-s",
            connector_id="slack",
            action_kind=ConnectorWriteActionKind.SLACK_POST_MESSAGE,
            risk_tier=WriteRiskTier.EXTERNAL_MUTATION,
            grant_scope=GrantScope.EXACT_PAYLOAD_ONCE,
            recipient_summary="C_ENG",
            subject_or_target="C_ENG",
            payload_preview="redacted",
            payload_digest="a" * 64,
            approval_id="appr-secret-1",
            job_id="job-secret-1",
            readback_supported=True,
            reversible=False,
        ),
        payload={"channel": "C_ENG", "text": "sk-proj-1234567890abcdefghijklmnop"},
        idempotency_key="sec-1",
    )
    governed_draft_store.put(secret_draft)
    assert GovernedDraftStore().get("op-reg-1", "sess-reg-1", "appr-secret-1") is None

    # MEDIUM #8: policy.py never downgrades risk_level below inferred tier.
    monkeypatch.setitem(
        TOOL_METADATA,
        "tmp_downgrade_test_tool",
        {"policy_modes": ["full"], "risk_level": "low"},
    )
    assert get_tool_risk_level("tmp_downgrade_test_tool") == "high"

    # MEDIUM #10: create_local_draft refuses oversize cleanly; append_local_note refuses empty content.
    tokens = set_runtime_context("sess-reg-1", "balanced", trust_principal=op.principal)
    try:
        session_low_risk_grant_store.grant_session(
            owner_principal_id="op-reg-1",
            operator_session_id="sess-reg-1",
            allowed_actions=[LowRiskActionKind.LOCAL_UNSENT_DRAFT, LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND],
            explicit_operator_opt_in=True,
            note_vault_root=vault_root,
        )
        too_long = json.loads(await create_local_draft_async("note", "r" * 257, "body"))
        assert too_long["status"] == "refused"
        assert too_long["reason"] == "draft_recipient_too_long"

        empty_note = json.loads(await append_local_note_async("empty.md", ""))
        assert empty_note["status"] == "refused"
        assert empty_note["reason"] == "note_content_empty"
    finally:
        reset_runtime_context(tokens)

    # LOW #11: stale connection_revision grant is rejected by native SDK evidence reader.
    async with db_engine.get_session() as s:
        s.add(
            ConnectorConnection(
                connection_id="conn-rev-1",
                owner_principal_id="op-reg-1",
                owner_session_id="sess-reg-1",
                connector_id="slack",
                manifest_digest=_sha256("slack-manifest"),
                auth_method="slack_oauth",
                vault_secret_key="connectors/slack/conn-rev-1",
                account_label="acme",
                state="ready",
                revision=2,
            )
        )
        s.add(
            ConnectorGrant(
                grant_id="grant-stale-rev",
                owner_principal_id="op-reg-1",
                owner_session_id="sess-reg-1",
                connector_id="slack",
                connection_id="conn-rev-1",
                connection_revision=1,
                capability_id="slack.messages.read",
                selectors_json='{"channel":"C1"}',
                state="active",
            )
        )
    monkeypatch.setattr(settings, "slack_connector_enabled", True)
    tokens2 = set_runtime_context("sess-reg-1", "safe", trust_principal=op.principal)
    try:
        st_stale, items_stale, reason_stale = await _read_local_connectors_async("slack", {})
        assert st_stale is ResearchSourceStatus.UNCONFIGURED
        assert items_stale == []
        assert reason_stale == "slack_read_consent_required"
    finally:
        reset_runtime_context(tokens2)

    # LOW #13: outer \x00 delimiter avoids false subsequence subsumption.
    sub_traces = [
        {"trace_id": "t1", "status": "completed", "steps": [{"tool_name": "read_file"}, {"tool_name": "wiki_search"}, {"tool_name": "create_local_draft"}]},
        {"trace_id": "t2", "status": "completed", "steps": [{"tool_name": "read_file"}, {"tool_name": "wiki_search"}, {"tool_name": "create_local_draft"}]},
        {"trace_id": "t3", "status": "completed", "steps": [{"tool_name": "file"}, {"tool_name": "wiki_search"}, {"tool_name": "create"}]},
        {"trace_id": "t4", "status": "completed", "steps": [{"tool_name": "file"}, {"tool_name": "wiki_search"}, {"tool_name": "create"}]},
    ]
    seqs = {c.tool_sequence for c in detect_repeated_tool_sequences(sub_traces)}
    assert ("read_file", "wiki_search", "create_local_draft") in seqs
    assert ("file", "wiki_search", "create") in seqs
