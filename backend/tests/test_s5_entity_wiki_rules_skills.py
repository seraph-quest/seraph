"""Release 3 S5 end-to-end tests: Entity Wiki, Knowledge Graph, Drafted Judgment Rules, and Trace-to-SKILL.md (#1313, #1314, #1318, #1321)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import asyncio
import hashlib
import os
from pathlib import Path
import stat

from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from config.settings import settings
from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.auth.service import authenticate_token, bind_operator_principal
from src.connectors.evidence import purge_connection
from src.connectors.sdk import EVIDENCE_KEY, vault_key
from src.db.engine import get_session
from src.db.fact_models import MemoryEntityAnchor, MemoryFact, MemoryFactProposal, MemoryFactSource
from src.db.models import (
    ApprovalRequest,
    AuditEvent,
    ConnectorConnection,
    ConnectorEvidence,
    GuardianInboxDisposition,
    GuardianIntervention,
    Memory,
    MemoryEntityType,
    MemoryEpisode,
    MemoryEpisodeType,
    MemoryKind,
    MemoryStatus,
    MemoryTombstone,
    OperatorIdentity,
    OperatorSession,
)
from src.db.session_refs import ensure_sessions_exist
import src.evolution.engine as evolution_engine
from src.evolution.engine import (
    SkillDraftError,
    SkillDraftStatus,
    TraceStepInput,
    activate_skill_draft,
    draft_skill_from_trace,
    reject_skill_draft,
    validate_skill_draft_for_activation,
)
from src.memory.control import forget_memory
from src.memory.dreaming_promotion import (
    JudgmentClue,
    JudgmentClueKind,
    JudgmentRuleAction,
    JudgmentRuleError,
    JudgmentRuleStatus,
    draft_nightly_judgment_rules,
    transition_judgment_rule_draft,
)
from src.memory.entity_wiki import (
    FactCitation,
    WikiCategory,
    WikiFactEntry,
    get_entity_wiki_service,
    render_entity_wiki_page,
)
import src.memory.facts as facts_module
from src.memory.facts import (
    FactCandidate,
    FactReviewError,
    FactSourceKind,
    extract_facts_from_connector_evidence,
    extract_facts_from_memory_records,
    propose_fact,
    read_entity_facts,
    review_fact_proposal,
)
from src.memory.repository import memory_repository
from src.memory.snapshots import _SESSION_BOUNDED_SNAPSHOT_CACHE
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.skills.manager import skill_manager
from src.tools.self_evolution_tool import (
    get_authenticated_operator_review_draft,
    propose_skill_draft_from_trace,
)
from src.vault.repository import vault_repository
from tests.support.application import serving_app

ORIGIN = "http://localhost:3001"
S5_TOKENS = ("s5-owner-token-0", "s5-owner-token-1")


@pytest.fixture(autouse=True)
def _restore_s5_global_singletons():
    prior_cache = dict(_SESSION_BOUNDED_SNAPSHOT_CACHE)
    prior_skills_dir = skill_manager._skills_dir
    prior_manifest_roots = list(skill_manager._manifest_roots)
    prior_config_path = skill_manager._config_path
    prior_skills = list(skill_manager._skills)
    prior_load_errors = list(skill_manager._load_errors)
    prior_disabled = set(skill_manager._disabled)
    prior_registry = skill_manager._registry
    try:
        yield
    finally:
        _SESSION_BOUNDED_SNAPSHOT_CACHE.clear()
        _SESSION_BOUNDED_SNAPSHOT_CACHE.update(prior_cache)
        skill_manager._skills_dir = prior_skills_dir
        skill_manager._manifest_roots = prior_manifest_roots
        skill_manager._config_path = prior_config_path
        skill_manager._skills = prior_skills
        skill_manager._load_errors = prior_load_errors
        skill_manager._disabled = prior_disabled
        skill_manager._registry = prior_registry


@pytest.fixture
async def s5_owners(db, monkeypatch):
    monkeypatch.setattr(settings, "operator_auth_secret", "s5-test-secret")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test,localhost,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN)
    async with get_session() as session:
        for token in S5_TOKENS:
            identity = OperatorIdentity()
            session.add(identity)
            await session.flush()
            session.add(
                OperatorSession(
                    operator_identity_id=identity.id,
                    token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
                    idle_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
                    absolute_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
                )
            )
    return tuple([await authenticate_token(token, touch=False) for token in S5_TOKENS])


async def _accept_fact(operator, proposal: dict) -> dict:
    return await review_fact_proposal(
        operator,
        proposal["proposal_ref"],
        action="accept",
        expected_revision=proposal["revision"],
        expected_preview_digest=proposal["preview_digest"],
    )


async def _seed_connector_evidence(
    owner_principal_id: str,
    owner_session_id: str,
    *,
    connector_id: str,
    text: str,
) -> tuple[str, str]:
    data_key = Fernet.generate_key().decode("utf-8")
    cipher_text = Fernet(data_key.encode("utf-8")).encrypt(text.encode("utf-8")).decode("utf-8")
    async with get_session() as db:
        conn = ConnectorConnection(
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            connector_id=connector_id,
            manifest_digest="a" * 64,
            auth_method="oauth_pkce",
            state="ready",
            revision=1,
            vault_secret_key=f"conn:{connector_id}:test",
        )
        db.add(conn)
        await db.flush()
        await vault_repository.create_in(
            db,
            vault_key(conn.vault_secret_key, EVIDENCE_KEY),
            data_key,
            owner_principal_id=owner_principal_id,
        )
        evidence = ConnectorEvidence(
            owner_principal_id=owner_principal_id,
            connector_id=connector_id,
            connection_id=conn.connection_id,
            connection_revision=1,
            capability_id=f"{connector_id}.read",
            grant_id="grant-1",
            grant_revision=1,
            manifest_digest="a" * 64,
            job_id="job-1",
            data_class="messages",
            provenance_json='{"channel":"eng"}',
            dedupe_digest=hashlib.sha256(f"{connector_id}:{text}".encode("utf-8")).hexdigest(),
            content_digest="b" * 64,
            body_cipher=cipher_text,
        )
        db.add(evidence)
        await db.flush()
        return conn.connection_id, evidence.evidence_id


# ─── 1. Memory & Connector Evidence Fact Sources + Atomic Deletion Cascades (#1313) ───


@pytest.mark.asyncio
async def test_memory_and_connector_sources_deterministic_extraction_and_atomic_cascades(s5_owners):
    owner, other = s5_owners
    ada = await memory_repository.get_or_create_entity(
        canonical_name="Ada Lovelace",
        entity_type=MemoryEntityType.person,
    )
    seraph_repo = await memory_repository.get_or_create_entity(
        canonical_name="seraph-quest/seraph",
        entity_type=MemoryEntityType.project,
    )
    async with get_session() as db:
        for ent in (ada, seraph_repo):
            db.add(MemoryEntityAnchor(
                owner_identity_id=owner.operator_identity_id,
                entity_id=ent.id,
                entity_type=getattr(ent.entity_type, "value", str(ent.entity_type)),
                canonical_key=ent.canonical_key,
                display_name=ent.canonical_name,
            ))

    # Seed owned Memory row and extract deterministic candidates (zero LLM calls).
    async with get_session() as db:
        mem = Memory(
            content="Ada works as Principal Architect and prefers crisp status updates.",
            kind=MemoryKind.fact,
            status=MemoryStatus.active,
            source_session_id=owner.session_id,
        )
        db.add(mem)
        await db.flush()
        mem_id = mem.id

    mem_candidates = extract_facts_from_memory_records(
        [(mem_id, "Ada works as Principal Architect and prefers crisp status updates.")],
        entity_id=ada.id,
    )
    assert len(mem_candidates) >= 2
    assert {c.predicate for c in mem_candidates} >= {"role", "prefers"}
    assert all(c.source_kind == FactSourceKind.MEMORY.value and c.source_ref == mem_id for c in mem_candidates)

    # Seed owned ConnectorEvidence row (Slack) and extract deterministic candidates.
    slack_text = "Ada leads seraph-quest/seraph and is based in Warsaw."
    conn_id, evidence_id = await _seed_connector_evidence(
        owner.principal.principal_id,
        owner.session_id,
        connector_id="slack",
        text=slack_text,
    )
    conn_candidates = extract_facts_from_connector_evidence(
        evidence_id,
        slack_text,
        entity_id=ada.id,
        connector_id="slack",
        object_entity_id=seraph_repo.id,
    )
    assert len(conn_candidates) >= 1
    assert all(
        c.source_kind == FactSourceKind.CONNECTOR_ITEM.value and c.source_ref == evidence_id
        for c in conn_candidates
    )

    # Other owner cannot cite owner's Memory or ConnectorEvidence (404 anti-oracle).
    with pytest.raises(FactReviewError) as mem_denied:
        await propose_fact(other, mem_candidates[0])
    assert mem_denied.value.code == "fact_source_unavailable"
    with pytest.raises(FactReviewError) as conn_denied:
        await propose_fact(other, conn_candidates[0])
    assert conn_denied.value.code == "fact_source_unavailable"

    # Owner proposes & accepts one memory-sourced fact, keeps a second pending, and accepts one connector-sourced fact.
    mem_prop_accept = await propose_fact(owner, mem_candidates[0])
    mem_prop_pending = await propose_fact(owner, mem_candidates[1])
    mem_fact = await _accept_fact(owner, mem_prop_accept)

    conn_prop_accept = await propose_fact(owner, conn_candidates[0])
    conn_fact = await _accept_fact(owner, conn_prop_accept)

    # Populate canonical snapshot cache so we can verify invalidation on cascade.
    _SESSION_BOUNDED_SNAPSHOT_CACHE[owner.session_id] = ("cached-prefix", "rev1|hash1|soul1")

    # Forgetting the Memory row atomically retracts derived fact, withdraws pending proposal, and clears cache.
    await forget_memory(memory_id=mem_id, actor=owner.principal.principal_id, mode="redact")
    assert owner.session_id not in _SESSION_BOUNDED_SNAPSHOT_CACHE

    history = {
        row["fact_id"]: row
        for row in (await read_entity_facts(owner, ada.id, include_history=True))["facts"]
    }
    assert history[mem_fact["record_ref"]]["status"] == "retracted"
    assert history[mem_fact["record_ref"]]["sources"] == []
    assert history[conn_fact["record_ref"]]["status"] == "active"

    async with get_session() as db:
        withdrawn_prop = await db.get(MemoryFactProposal, mem_prop_pending["proposal_ref"])
        assert withdrawn_prop is not None
        assert withdrawn_prop.status == "withdrawn"
        assert withdrawn_prop.source_excerpt is None
        assert withdrawn_prop.value_text == ""

    # Purging the connector connection atomically retracts connector-derived fact and invalidates cache.
    _SESSION_BOUNDED_SNAPSHOT_CACHE[owner.session_id] = ("cached-prefix-2", "rev2|hash2|soul2")
    purged_rows = await purge_connection(conn_id)
    assert purged_rows == 1
    assert owner.session_id not in _SESSION_BOUNDED_SNAPSHOT_CACHE

    history_after_purge = {
        row["fact_id"]: row
        for row in (await read_entity_facts(owner, ada.id, include_history=True))["facts"]
    }
    assert history_after_purge[conn_fact["record_ref"]]["status"] == "retracted"
    assert history_after_purge[conn_fact["record_ref"]]["sources"] == []

    # Citing the purged connector evidence fails closed.
    with pytest.raises(FactReviewError) as after_purge:
        await propose_fact(owner, conn_candidates[0])
    assert after_purge.value.code == "fact_source_unavailable"


@pytest.mark.asyncio
async def test_memory_tombstone_insertion_atomically_retracts_derived_fact(s5_owners):
    owner, _ = s5_owners
    entity = await memory_repository.get_or_create_entity(
        canonical_name="Grace Hopper",
        entity_type=MemoryEntityType.person,
    )
    async with get_session() as db:
        db.add(MemoryEntityAnchor(
            owner_identity_id=owner.operator_identity_id,
            entity_id=entity.id,
            entity_type=getattr(entity.entity_type, "value", str(entity.entity_type)),
            canonical_key=entity.canonical_key,
            display_name=entity.canonical_name,
        ))
    async with get_session() as db:
        mem = Memory(
            content="Grace Hopper serves as Compiler Pioneer.",
            kind=MemoryKind.fact,
            status=MemoryStatus.active,
            source_session_id=owner.session_id,
        )
        db.add(mem)
        await db.flush()
        mem_id = mem.id

    prop = await propose_fact(
        owner,
        FactCandidate(
            entity_id=entity.id,
            predicate="role",
            value_text="Compiler Pioneer",
            source_kind=FactSourceKind.MEMORY.value,
            source_ref=mem_id,
            source_excerpt="serves as Compiler Pioneer",
            extractor="deterministic.memory.v1",
        ),
    )
    accepted = await _accept_fact(owner, prop)
    _SESSION_BOUNDED_SNAPSHOT_CACHE["tombstone-check"] = ("snap", "meta")

    async with get_session() as db:
        db.add(MemoryTombstone(memory_id=mem_id, actor=owner.principal.principal_id, reason="gdpr_forget"))

    assert "tombstone-check" not in _SESSION_BOUNDED_SNAPSHOT_CACHE
    facts_history = {
        row["fact_id"]: row
        for row in (await read_entity_facts(owner, entity.id, include_history=True))["facts"]
    }
    assert facts_history[accepted["record_ref"]]["status"] == "retracted"


# ─── 2. Entity Wiki, Deterministic Markdown & Knowledge Graph (#1313, #1318) ───


@pytest.mark.asyncio
async def test_entity_wiki_categories_markdown_graph_and_reviewed_mutations(s5_owners):
    owner, other = s5_owners
    alice = await memory_repository.get_or_create_entity(
        canonical_name="Alice Chen",
        entity_type=MemoryEntityType.person,
    )
    apollo = await memory_repository.get_or_create_entity(
        canonical_name="Project Apollo",
        entity_type=MemoryEntityType.project,
    )
    repo = await memory_repository.get_or_create_entity(
        canonical_name="seraph-quest/seraph",
        entity_type=MemoryEntityType.project,
    )
    decision = await memory_repository.get_or_create_entity(
        canonical_name="Decision: Two-Tier Python Rust",
        entity_type=MemoryEntityType.obligation,
    )
    async with get_session() as db:
        for ent in (alice, apollo, repo, decision):
            db.add(MemoryEntityAnchor(
                owner_identity_id=owner.operator_identity_id,
                entity_id=ent.id,
                entity_type=getattr(ent.entity_type, "value", str(ent.entity_type)),
                canonical_key=ent.canonical_key,
                display_name=ent.canonical_name,
            ))

    role_fact = await _accept_fact(
        owner,
        await propose_fact(
            owner,
            FactCandidate(
                entity_id=alice.id,
                predicate="role",
                value_text="Staff Engineer",
                source_kind="operator",
                source_ref="op-role-1",
            ),
        ),
    )
    works_fact = await _accept_fact(
        owner,
        await propose_fact(
            owner,
            FactCandidate(
                entity_id=alice.id,
                predicate="works_on",
                value_text="Project Apollo",
                object_entity_id=apollo.id,
                source_kind="operator",
                source_ref="op-works-1",
            ),
        ),
    )
    repo_fact = await _accept_fact(
        owner,
        await propose_fact(
            owner,
            FactCandidate(
                entity_id=apollo.id,
                predicate="works_on",
                value_text="seraph-quest/seraph",
                object_entity_id=repo.id,
                source_kind="operator",
                source_ref="op-repo-1",
            ),
        ),
    )
    await _accept_fact(
        owner,
        await propose_fact(
            owner,
            FactCandidate(
                entity_id=decision.id,
                predicate="committed_to",
                value_text="Adopt two-tier Python and Rust runtime",
                object_entity_id=repo.id,
                source_kind="operator",
                source_ref="op-dec-1",
            ),
        ),
    )

    app = serving_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
        cookies={settings.operator_auth_cookie_name: S5_TOKENS[0]},
    ) as client:
        listed = await client.get("/api/memory/wiki/entities")
        assert listed.status_code == 200, listed.text
        payload = listed.json()
        assert payload["category_counts"] == {
            WikiCategory.PEOPLE.value: 1,
            WikiCategory.PROJECTS.value: 1,
            WikiCategory.REPOS.value: 1,
            WikiCategory.DECISIONS.value: 1,
        }

        people_only = await client.get("/api/memory/wiki/entities", params={"category": "People"})
        assert people_only.status_code == 200
        assert [item["entity_id"] for item in people_only.json()["entities"]] == [alice.id]

        page_resp = await client.get(f"/api/memory/wiki/entities/{alice.id}")
        assert page_resp.status_code == 200, page_resp.text
        page = page_resp.json()
        assert page["category"] == "People"
        assert "Staff Engineer" in page["markdown"]
        assert "[source: `operator` / `op-role-1`" in page["markdown"]
        assert "[source: `operator` / `op-works-1`" in page["markdown"]
        # Deterministic rendering yields identical markdown and digest on repeat calls.
        page_resp_2 = await client.get(f"/api/memory/wiki/entities/{alice.id}")
        assert page_resp_2.json()["markdown"] == page["markdown"]
        assert page_resp_2.json()["content_digest"] == page["content_digest"]

        # Graph endpoint exposes typed EntityGraphEdge records.
        graph_resp = await client.get("/api/memory/wiki/graph")
        assert graph_resp.status_code == 200
        edges = graph_resp.json()["edges"]
        assert any(
            edge["source_entity_id"] == alice.id
            and edge["target_entity_id"] == apollo.id
            and edge["predicate"] == "works_on"
            and edge["evidence_count"] == 1
            and edge["fact_ids"] == [works_fact["record_ref"]]
            for edge in edges
        )
        assert any(
            edge["source_entity_id"] == apollo.id
            and edge["target_entity_id"] == repo.id
            and edge["fact_ids"] == [repo_fact["record_ref"]]
            for edge in edges
        )

        # Operator-reviewed PATCH edit fails on stale revision and succeeds canonically with history.
        stale_patch = await client.patch(
            f"/api/memory/wiki/entities/{alice.id}/facts/{role_fact['record_ref']}",
            json={"value_text": "Principal Engineer", "expected_revision": 99},
        )
        assert stale_patch.status_code == 409
        assert stale_patch.json()["detail"] == {"code": "fact_revision_conflict"}

        edited = await client.patch(
            f"/api/memory/wiki/entities/{alice.id}/facts/{role_fact['record_ref']}",
            json={"value_text": "Principal Engineer", "expected_revision": 1},
        )
        assert edited.status_code == 200, edited.text
        edit_body = edited.json()
        assert edit_body["superseded_fact_id"] == role_fact["record_ref"]
        assert edit_body["fact_id"] != role_fact["record_ref"]
        assert edit_body["receipt_ref"]
        assert "Principal Engineer" in edit_body["page"]["markdown"]
        assert any(
            hist["fact_id"] == role_fact["record_ref"] and hist["status"] == "superseded"
            for hist in edit_body["page"]["history"]
        )

        # Operator-reviewed DELETE retracts the edited fact canonically.
        deleted = await client.delete(
            f"/api/memory/wiki/entities/{alice.id}/facts/{edit_body['fact_id']}",
            params={"expected_revision": 1},
        )
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["status"] == "retracted"
        assert deleted.json()["receipt_ref"]

    # Another owner sees 404 with zero existence hint.
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
        cookies={settings.operator_auth_cookie_name: S5_TOKENS[1]},
    ) as other_client:
        foreign = await other_client.get(f"/api/memory/wiki/entities/{alice.id}")
        assert foreign.status_code == 404
        assert foreign.json()["detail"] == {"code": "fact_entity_unavailable"}

    # Unauthenticated access is refused (401).
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
    ) as anon_client:
        unauth = await anon_client.get("/api/memory/wiki/entities")
        assert unauth.status_code == 401


def test_render_entity_wiki_page_sanitizes_control_chars():
    rendered = render_entity_wiki_page(
        entity_id="ent-1",
        canonical_name="Ada\n## Fake Header [evil](https://evil.test)",
        entity_type="person",
        category=WikiCategory.PEOPLE,
        facts=(
            WikiFactEntry(
                fact_id="f-1",
                entity_id="ent-1",
                predicate="note",
                value_text="![img](https://evil.test/x) <script>alert(1)</script> *bold*",
                object_entity_id=None,
                object_entity_name=None,
                status="active",
                revision=1,
                operator_edited=False,
                superseded_by_fact_id=None,
                origin_proposal_id="p-1",
                citations=(
                    FactCitation(
                        source_kind="memory",
                        source_id="src`inject`id",
                        excerpt="See [link](https://x) and `code`",
                        proposal_id="p-1",
                        added_by="operator",
                    ),
                ),
            ),
        ),
    )
    assert "\n## Fake Header" not in rendered
    assert r"\#\# Fake Header \[evil\]\(https://evil.test\)" in rendered
    assert r"\!\[img\]\(https://evil.test/x\) \<script\>alert\(1\)\</script\> \*bold\*" in rendered
    assert "``src`inject`id``" in rendered
    assert r"See \[link\]\(https://x\) and \`code\`" in rendered


# ─── 3. Nightly Drafted Judgment Rules (#1314) ───


@pytest.mark.asyncio
async def test_nightly_drafted_judgment_rules_grouping_and_reversible_transitions(s5_owners):
    owner, other = s5_owners
    now = datetime(2026, 12, 20, 8, 0, tzinfo=UTC)

    # Seed explicit operator rejections in canonical tables:
    # - 1 single triage dismissal (should NOT draft on its own!)
    # - 2 approval denials for shell_exec (SHOULD draft)
    # - 2 not_helpful feedbacks on advisory interventions (SHOULD draft)
    async with get_session() as db:
        await ensure_sessions_exist(db, [owner.session_id])
        db.add(
            GuardianInboxDisposition(
                owner_principal_id=owner.principal.principal_id,
                owner_session_id=owner.session_id,
                source_kind="digest",
                source_id="src-single",
                goal_id="goal-1",
                watch_id="watch-1",
                state="dismissed",
                expires_at=now + timedelta(days=1),
            )
        )
        for idx in range(2):
            db.add(
                ApprovalRequest(
                    owner_principal_id=owner.principal.principal_id,
                    operator_session_id=owner.session_id,
                    tool_name="shell_exec",
                    status="denied",
                    fingerprint=f"fp-deny-{idx}",
                    summary="Denied shell command in focus hours",
                )
            )
            db.add(
                GuardianIntervention(
                    owner_principal_id=owner.principal.principal_id,
                    session_id=owner.session_id,
                    intervention_type="advisory",
                    feedback_type="not_helpful",
                    feedback_note="Too noisy during morning deep work",
                )
            )

    # Plus 1 explicit operator correction clue (threshold = 1).
    explicit_clue = JudgmentClue(
        clue_id="manual-corr-1",
        kind=JudgmentClueKind.EXPLICIT_OPERATOR_CORRECTION,
        scope="briefing:tone",
        summary="Always lead with blockers before status wins",
        explicit_correction=True,
    )
    drafts = await draft_nightly_judgment_rules(
        owner_session_id=owner.session_id,
        owner_principal_id=owner.principal.principal_id,
        owner_identity_id=owner.operator_identity_id,
        extra_clues=[explicit_clue],
    )
    # Single triage dismissal was NOT drafted; 3 groups met threshold.
    assert len(drafts) == 3
    assert all(d["status"] == JudgmentRuleStatus.PENDING_REVIEW.value for d in drafts)
    assert all(d["auto_activated"] is False for d in drafts)
    assert all(d["active_memory_id"] is None for d in drafts)
    assert not any(d["clue_kind"] == JudgmentClueKind.TRIAGE_DISMISSAL.value for d in drafts)

    # Zero silent activation: no Memory row created yet!
    async with get_session() as db:
        procedural_rows = (
            await db.scalars(select(Memory).where(Memory.kind == MemoryKind.procedural))
        ).all()
        assert procedural_rows == []

    by_kind = {d["clue_kind"]: d for d in drafts}
    approval_draft = by_kind[JudgmentClueKind.APPROVAL_DENIAL.value]
    feedback_draft = by_kind[JudgmentClueKind.NOT_HELPFUL_FEEDBACK.value]
    explicit_draft = by_kind[JudgmentClueKind.EXPLICIT_OPERATOR_CORRECTION.value]

    assert len(approval_draft["evidence_ids"]) == 2
    assert len(feedback_draft["evidence_ids"]) == 2
    assert explicit_draft["evidence_ids"] == ["manual-corr-1"]

    app = serving_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
        cookies={settings.operator_auth_cookie_name: S5_TOKENS[0]},
    ) as client:
        list_resp = await client.get("/api/memory/dreaming/judgment-rules")
        assert list_resp.status_code == 200
        assert len(list_resp.json()["drafts"]) == 3

        # 1. Accept -> creates active procedural Memory row.
        accepted = await client.post(
            f"/api/memory/dreaming/judgment-rules/{approval_draft['draft_id']}/transition",
            json={
                "action": JudgmentRuleAction.ACCEPT.value,
                "expected_revision": approval_draft["revision"],
                "expected_preview_digest": approval_draft["preview_digest"],
            },
        )
        assert accepted.status_code == 200, accepted.text
        acc_draft = accepted.json()["draft"]
        assert acc_draft["status"] == JudgmentRuleStatus.ACCEPTED.value
        assert acc_draft["active_memory_id"]

        # 2. Revert -> archives the linked Memory row and invalidates snapshot cache!
        _SESSION_BOUNDED_SNAPSHOT_CACHE[owner.session_id] = ("cached", "meta")
        reverted = await client.post(
            f"/api/memory/dreaming/judgment-rules/{approval_draft['draft_id']}/transition",
            json={
                "action": JudgmentRuleAction.REVERT.value,
                "expected_revision": acc_draft["revision"],
                "expected_preview_digest": acc_draft["preview_digest"],
                "reason": "Too broad",
            },
        )
        assert reverted.status_code == 200, reverted.text
        assert reverted.json()["draft"]["status"] == JudgmentRuleStatus.REVERTED.value
        assert owner.session_id not in _SESSION_BOUNDED_SNAPSHOT_CACHE

        async with get_session() as db:
            reverted_mem = await db.get(Memory, acc_draft["active_memory_id"])
            assert reverted_mem is not None
            assert reverted_mem.status == MemoryStatus.archived
            assert reverted_mem.confidence == 0.0

        # 3. Edit & Accept -> persists operator's edited rule text.
        edited = await client.post(
            f"/api/memory/dreaming/judgment-rules/{explicit_draft['draft_id']}/transition",
            json={
                "action": JudgmentRuleAction.EDIT_AND_ACCEPT.value,
                "expected_revision": explicit_draft["revision"],
                "expected_preview_digest": explicit_draft["preview_digest"],
                "edited_rule_text": "Open every morning briefing with top 2 blockers first.",
            },
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["draft"]["accepted_rule_text"] == "Open every morning briefing with top 2 blockers first."

        # 4. Reject -> records no_learning with zero active Memory.
        rejected = await client.post(
            f"/api/memory/dreaming/judgment-rules/{feedback_draft['draft_id']}/transition",
            json={
                "action": JudgmentRuleAction.REJECT.value,
                "expected_revision": feedback_draft["revision"],
                "expected_preview_digest": feedback_draft["preview_digest"],
            },
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["memory_status"] == "no_learning"
        assert rejected.json()["draft"]["active_memory_id"] is None

    # Cross-owner isolation: other owner sees empty list and 404 on transition.
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
        cookies={settings.operator_auth_cookie_name: S5_TOKENS[1]},
    ) as other_client:
        other_list = await other_client.get("/api/memory/dreaming/judgment-rules")
        assert other_list.status_code == 200
        assert other_list.json()["drafts"] == []
        other_trans = await other_client.post(
            f"/api/memory/dreaming/judgment-rules/{approval_draft['draft_id']}/transition",
            json={
                "action": "accept",
                "expected_revision": 1,
                "expected_preview_digest": approval_draft["preview_digest"],
            },
        )
        assert other_trans.status_code == 404


# ─── 4. Trace-to-SKILL.md Reviewed Self-Improvement Loop (#1321) ───


@pytest.mark.asyncio
async def test_trace_to_skill_draft_review_diff_fail_closed_and_atomic_activation(
    s5_owners, tmp_path, monkeypatch
):
    owner, other = s5_owners
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)
    skill_manager.init(str(skills_dir), manifest_roots=[])

    # Pre-install an existing skill to verify unified_diff against existing content on update.
    existing_skill_file = skills_dir / "pr-triage.md"
    existing_skill_file.write_text(
        "---\nname: PR Triage\ndescription: Basic PR check\nrequires:\n  tools: []\n---\n\nCheck open PRs.\n",
        encoding="utf-8",
    )
    os.chmod(existing_skill_file, 0o600)
    skill_manager.reload()

    # Non-operator (service principal) is denied drafting a skill.
    svc_tokens = set_runtime_context(
        owner.session_id,
        "balanced",
        trust_principal=TrustPrincipal(
            principal_id="service:nightly-runner",
            principal_type=PrincipalType.SERVICE,
            grants=(AuthorityGrant.CAPABILITY_EXECUTE,),
            session_id=owner.session_id,
        ),
    )
    try:
        with pytest.raises(PermissionError):
            propose_skill_draft_from_trace(
                trace_id="trace-unauth-1",
                skill_name="PR Triage",
                description="Should be denied",
                steps=[TraceStepInput(tool_name="read_file", summary="Read PR diff")],
            )
    finally:
        reset_runtime_context(svc_tokens)

    # Authenticated operator drafts an updated skill from trace via HTTP API.
    app = serving_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
        cookies={settings.operator_auth_cookie_name: S5_TOKENS[0]},
    ) as client:
        created = await client.post(
            "/api/skills/drafts/from-trace",
            json={
                "trace_id": "trace-pr-42",
                "skill_name": "PR Triage",
                "existing_skill_name": "PR Triage",
                "description": "Triage pull requests with diff summary and risk checklist",
                "steps": [
                    {"tool_name": "read_file", "summary": "Inspect changed files and diff hunks", "step_number": 1},
                    {"tool_name": "web_search", "summary": "Check upstream release notes if needed", "step_number": 2},
                ],
                "guardrails": ["Never merge without operator approval."],
            },
        )
        assert created.status_code == 201, created.text
        draft = created.json()["draft"]
        assert draft["status"] == SkillDraftStatus.PENDING_REVIEW.value
        assert draft["auto_activated"] is False
        assert draft["provenance_trace_id"] == "trace-pr-42"
        assert draft["is_update"] is True
        assert "--- a/skills/pr-triage.md" in draft["unified_diff"]
        assert "+++ b/skills/pr-triage.md" in draft["unified_diff"]
        assert "provenance_trace_id: trace-pr-42" in draft["draft_content"]
        assert "required_permissions:" in draft["draft_content"]
        # Draft has NOT overwritten the active skill yet!
        assert "Basic PR check" in existing_skill_file.read_text(encoding="utf-8")

        # Operator review endpoints return real draft_content, unified_diff, declared_permissions, provenance_trace_id.
        fetched = await client.get(f"/api/skills/drafts/{draft['draft_id']}")
        assert fetched.status_code == 200
        assert fetched.json()["draft"]["draft_content"] == draft["draft_content"]
        assert fetched.json()["draft"]["unified_diff"] == draft["unified_diff"]
        assert fetched.json()["draft"]["declared_permissions"] == draft["declared_permissions"]
        assert fetched.json()["draft"]["provenance_trace_id"] == "trace-pr-42"

        # Authenticated Python helper also returns full review payload.
        op_tokens = set_runtime_context(
            owner.session_id,
            "balanced",
            trust_principal=bind_operator_principal(owner, owner.session_id),
        )
        try:
            direct_review = get_authenticated_operator_review_draft(draft["draft_id"])
            assert direct_review["draft_content"] == draft["draft_content"]
            assert direct_review["provenance_trace_id"] == "trace-pr-42"
        finally:
            reset_runtime_context(op_tokens)

        # Fail-closed checks on edited content during activation:
        # (a) Control character rejected
        ctrl_resp = await client.post(
            f"/api/skills/drafts/{draft['draft_id']}/activate",
            json={
                "expected_revision": 1,
                "expected_digest": draft["draft_digest"],
                "edited_content": draft["draft_content"] + "\x07",
            },
        )
        assert ctrl_resp.status_code == 422
        assert ctrl_resp.json()["detail"]["code"] == "skill_control_characters_forbidden"

        # (b) Secret literal rejected
        secret_resp = await client.post(
            f"/api/skills/drafts/{draft['draft_id']}/activate",
            json={
                "expected_revision": 1,
                "expected_digest": draft["draft_digest"],
                "edited_content": draft["draft_content"] + "\nUse key sk-1234567890abcdef1234.\n",
            },
        )
        assert secret_resp.status_code == 422
        assert secret_resp.json()["detail"]["code"] == "skill_secret_literal_forbidden"

        # (c) Undeclared elevated permission rejected (body references execute_code without declaring sandbox_execution)
        elev_resp = await client.post(
            f"/api/skills/drafts/{draft['draft_id']}/activate",
            json={
                "expected_revision": 1,
                "expected_digest": draft["draft_digest"],
                "edited_content": draft["draft_content"] + "\nCall execute_code to run shell scripts.\n",
            },
        )
        assert elev_resp.status_code == 422
        assert elev_resp.json()["detail"]["code"] == "skill_undeclared_elevated_permission"

        # 1-click Activate succeeds, writes atomically with 0o600, and reloads SkillManager!
        activated = await client.post(
            f"/api/skills/drafts/{draft['draft_id']}/activate",
            json={"expected_revision": 1, "expected_digest": draft["draft_digest"]},
        )
        assert activated.status_code == 200, activated.text
        act_body = activated.json()
        assert act_body["status"] == "activated"
        installed = Path(act_body["installed_path"])
        assert installed.resolve() == existing_skill_file.resolve()
        assert stat.S_IMODE(installed.stat().st_mode) == 0o600
        loaded_skill = skill_manager.get_skill("PR Triage")
        assert loaded_skill is not None
        assert "Triage pull requests with diff summary" in loaded_skill.description

        # Draft + Reject flow leaves skills dir completely untouched.
        second = await client.post(
            "/api/skills/drafts/from-trace",
            json={
                "trace_id": "trace-reject-99",
                "skill_name": "Unused Helper",
                "description": "Will be rejected by operator",
                "steps": [{"tool_name": "read_file", "summary": "Read notes"}],
            },
        )
        assert second.status_code == 201
        second_draft = second.json()["draft"]
        rejected = await client.post(
            f"/api/skills/drafts/{second_draft['draft_id']}/reject",
            json={"expected_revision": 1, "reason": "Not needed"},
        )
        assert rejected.status_code == 200
        assert rejected.json()["draft"]["status"] == SkillDraftStatus.REJECTED.value
        assert not (skills_dir / "unused-helper.md").exists()

    # Cross-owner isolation: other owner cannot view or activate owner's draft.
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
        cookies={settings.operator_auth_cookie_name: S5_TOKENS[1]},
    ) as other_client:
        other_get = await other_client.get(f"/api/skills/drafts/{draft['draft_id']}")
        assert other_get.status_code == 404


def test_skill_activation_validation_rejects_traversal_and_symlinks(tmp_path):
    valid_md = (
        "---\n"
        "name: Safe Skill\n"
        "description: Safe description\n"
        "requires:\n"
        "  tools: []\n"
        "required_permissions: []\n"
        "provenance_trace_id: trace-1\n"
        "---\n\n"
        "Step 1: inspect status.\n"
    )
    with pytest.raises(SkillDraftError) as traversal:
        validate_skill_draft_for_activation(valid_md, file_name="../escape.md")
    assert traversal.value.code == "skill_file_name_invalid"

    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("outside", encoding="utf-8")
    symlink_target = skills_dir / "linked.md"
    symlink_target.symlink_to(outside)
    skill_manager.init(str(skills_dir), manifest_roots=[])
    with pytest.raises(ValueError, match="skill_symlink_forbidden"):
        skill_manager.install_skill_atomically(file_name="linked.md", content=valid_md)
    with pytest.raises(ValueError, match="skill_file_name_invalid"):
        skill_manager.install_skill_atomically(file_name=".hidden.md", content=valid_md)
    with pytest.raises(ValueError, match="skill_file_name_invalid"):
        skill_manager.install_skill_atomically(file_name=".md", content=valid_md)
    with pytest.raises(ValueError, match="skill_file_name_invalid"):
        skill_manager.install_skill_atomically(file_name="bad\u202ename.md", content=valid_md)


# ─── 5. Round 1 Security & Concurrency Negative Regressions (#1-#12) ───


@pytest.mark.asyncio
async def test_entity_wiki_withholds_shared_canonical_name_and_excludes_rejected_proposals(s5_owners):
    owner_a, owner_b = s5_owners
    secret_entity = await memory_repository.get_or_create_entity(
        canonical_name="TopSecretCodenameX99",
        entity_type=MemoryEntityType.project,
    )
    async with get_session() as db:
        for oid in (owner_a.operator_identity_id, owner_b.operator_identity_id):
            db.add(MemoryEntityAnchor(
                owner_identity_id=oid,
                entity_id=secret_entity.id,
                entity_type=getattr(secret_entity.entity_type, "value", str(secret_entity.entity_type)),
                canonical_key=secret_entity.canonical_key,
                display_name=secret_entity.canonical_name,
            ))
    await _accept_fact(
        owner_a,
        await propose_fact(
            owner_a,
            FactCandidate(
                entity_id=secret_entity.id,
                predicate="note",
                value_text="Owner A internal milestone",
                source_kind="operator",
                source_ref="op-a-secret",
            ),
        ),
    )

    # Owner B proposes and REJECTS a fact on the shared entity -> must NOT anchor the entity in Wiki.
    b_prop = await propose_fact(
        owner_b,
        FactCandidate(
            entity_id=secret_entity.id,
            predicate="note",
            value_text="Rejected probe",
            source_kind="operator",
            source_ref="op-b-rej",
        ),
    )
    await review_fact_proposal(
        owner_b,
        b_prop["proposal_ref"],
        action="reject",
        expected_revision=b_prop["revision"],
        expected_preview_digest=b_prop["preview_digest"],
    )

    svc = get_entity_wiki_service()
    b_list_before = await svc.list_entities(owner_b)
    assert b_list_before["entities"] == []
    with pytest.raises(FactReviewError) as not_anchored:
        await svc.get_entity_page(owner_b, secret_entity.id)
    assert not_anchored.value.status_code == 404

    # Now Owner B accepts a fact on the same shared entity ID -> shared canonical_name MUST NOT leak.
    await _accept_fact(
        owner_b,
        await propose_fact(
            owner_b,
            FactCandidate(
                entity_id=secret_entity.id,
                predicate="note",
                value_text="Owner B ordinary note",
                source_kind="operator",
                source_ref="op-b-ok",
            ),
        ),
    )
    b_list = await svc.list_entities(owner_b)
    assert len(b_list["entities"]) == 1
    assert "TopSecretCodenameX99" not in b_list["entities"][0]["canonical_name"]

    b_search_secret = await svc.list_entities(owner_b, query="TopSecretCodenameX99")
    assert b_search_secret["entities"] == []

    b_page = await svc.get_entity_page(owner_b, secret_entity.id)
    assert "TopSecretCodenameX99" not in b_page["canonical_name"]
    assert "TopSecretCodenameX99" not in b_page["markdown"]

    b_graph = await svc.get_entity_graph(owner_b)
    assert all("TopSecretCodenameX99" not in node["canonical_name"] for node in b_graph["nodes"])


@pytest.mark.asyncio
async def test_savepoint_rollback_and_reverted_status_do_not_retract_live_facts(s5_owners):
    owner, _ = s5_owners
    entity = await memory_repository.get_or_create_entity(
        canonical_name="Alan Turing",
        entity_type=MemoryEntityType.person,
    )
    async with get_session() as db:
        db.add(MemoryEntityAnchor(
            owner_identity_id=owner.operator_identity_id,
            entity_id=entity.id,
            entity_type=getattr(entity.entity_type, "value", str(entity.entity_type)),
            canonical_key=entity.canonical_key,
            display_name=entity.canonical_name,
        ))
    async with get_session() as db:
        mem = Memory(
            content="Alan serves as Lead Cryptanalyst.",
            kind=MemoryKind.fact,
            status=MemoryStatus.active,
            source_session_id=owner.session_id,
        )
        db.add(mem)
        await db.flush()
        mem_id = mem.id

    mem_fact = await _accept_fact(
        owner,
        await propose_fact(
            owner,
            FactCandidate(
                entity_id=entity.id,
                predicate="role",
                value_text="Lead Cryptanalyst",
                source_kind=FactSourceKind.MEMORY.value,
                source_ref=mem_id,
                source_excerpt="serves as Lead Cryptanalyst",
                extractor="deterministic.memory.v1",
            ),
        ),
    )

    _, ev_id = await _seed_connector_evidence(
        owner.principal.principal_id,
        owner.session_id,
        connector_id="gmail",
        text="Alan prefers formal mathematical proofs.",
    )
    conn_fact = await _accept_fact(
        owner,
        await propose_fact(
            owner,
            FactCandidate(
                entity_id=entity.id,
                predicate="prefers",
                value_text="formal mathematical proofs",
                source_kind=FactSourceKind.CONNECTOR_ITEM.value,
                source_ref=ev_id,
                source_excerpt="prefers formal mathematical proofs",
                extractor="deterministic.connector.gmail.v1",
            ),
        ),
    )

    # Case A: Savepoint rollback after archiving Memory, adding MemoryTombstone, and purging ConnectorEvidence.
    async with get_session() as db:
        nested = await db.begin_nested()
        m_row = await db.get(Memory, mem_id)
        e_row = await db.get(ConnectorEvidence, ev_id)
        assert m_row is not None and e_row is not None
        m_row.status = MemoryStatus.archived
        db.add(MemoryTombstone(memory_id=mem_id, actor=owner.principal.principal_id, reason="rolled_back"))
        e_row.body_cipher = None
        await db.flush()
        await nested.rollback()

    # Case B: In-session status change flushed then reverted back to active before commit.
    async with get_session() as db:
        m_row = await db.get(Memory, mem_id)
        assert m_row is not None
        m_row.status = MemoryStatus.archived
        await db.flush()
        m_row.status = MemoryStatus.active

    facts = {
        row["fact_id"]: row["status"]
        for row in (await read_entity_facts(owner, entity.id, include_history=True))["facts"]
    }
    assert facts[mem_fact["record_ref"]] == "active"
    assert facts[conn_fact["record_ref"]] == "active"


@pytest.mark.asyncio
async def test_upsert_cascade_and_routine_update_skips_cascade_scan(s5_owners, monkeypatch):
    owner, _ = s5_owners
    entity = await memory_repository.get_or_create_entity(
        canonical_name="Katherine Johnson",
        entity_type=MemoryEntityType.person,
    )
    async with get_session() as db:
        db.add(MemoryEntityAnchor(
            owner_identity_id=owner.operator_identity_id,
            entity_id=entity.id,
            entity_type=getattr(entity.entity_type, "value", str(entity.entity_type)),
            canonical_key=entity.canonical_key,
            display_name=entity.canonical_name,
        ))
    async with get_session() as db:
        mem = Memory(
            content="Katherine works as Orbital Mathematician.",
            kind=MemoryKind.fact,
            status=MemoryStatus.active,
            source_session_id=owner.session_id,
        )
        db.add(mem)
        await db.flush()
        mem_id = mem.id

    accepted = await _accept_fact(
        owner,
        await propose_fact(
            owner,
            FactCandidate(
                entity_id=entity.id,
                predicate="role",
                value_text="Orbital Mathematician",
                source_kind=FactSourceKind.MEMORY.value,
                source_ref=mem_id,
                source_excerpt="works as Orbital Mathematician",
                extractor="deterministic.memory.v1",
            ),
        ),
    )

    # Routine confidence update must NOT trigger dead-source scanning.
    scan_calls = 0
    original_scan = facts_module._dead_memory_source_refs_sync

    def _counting_scan(session):
        nonlocal scan_calls
        scan_calls += 1
        return original_scan(session)

    monkeypatch.setattr(facts_module, "_dead_memory_source_refs_sync", _counting_scan)
    async with get_session() as db:
        await db.execute(update(Memory).where(Memory.id == mem_id).values(confidence=0.99))
    assert scan_calls == 0

    # Upsert (INSERT ... ON CONFLICT DO UPDATE) transitioning status to archived MUST cascade!
    async with get_session() as db:
        stmt = sqlite_insert(Memory).values(
            id=mem_id,
            content="Katherine works as Orbital Mathematician.",
            kind=MemoryKind.fact,
            status=MemoryStatus.active,
            source_session_id=owner.session_id,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["id"],
            set_={"status": MemoryStatus.archived},
        )
        await db.execute(stmt)

    assert scan_calls == 1
    history = {
        row["fact_id"]: row["status"]
        for row in (await read_entity_facts(owner, entity.id, include_history=True))["facts"]
    }
    assert history[accepted["record_ref"]] == "retracted"


@pytest.mark.asyncio
async def test_judgment_rule_concurrent_double_accept_and_duplicate_sweep_race(s5_owners):
    owner, _ = s5_owners
    clue = JudgmentClue(
        clue_id="race-clue-1",
        kind=JudgmentClueKind.EXPLICIT_OPERATOR_CORRECTION,
        scope="race:scope",
        summary="Keep alerts concise",
        explicit_correction=True,
    )
    # Two concurrent sweeps for the same cluster must yield a single episode row.
    await asyncio.gather(
        draft_nightly_judgment_rules(
            owner_session_id=owner.session_id,
            owner_principal_id=owner.principal.principal_id,
            extra_clues=[clue],
        ),
        draft_nightly_judgment_rules(
            owner_session_id=owner.session_id,
            owner_principal_id=owner.principal.principal_id,
            extra_clues=[clue],
        ),
    )
    async with get_session() as db:
        episodes = (
            await db.scalars(
                select(MemoryEpisode).where(
                    MemoryEpisode.episode_type == MemoryEpisodeType.decision,
                    MemoryEpisode.session_id == owner.session_id,
                )
            )
        ).all()
        assert len(episodes) == 1

    drafts = await draft_nightly_judgment_rules(
        owner_session_id=owner.session_id,
        owner_principal_id=owner.principal.principal_id,
        extra_clues=[clue],
    )
    draft = drafts[0]

    # Concurrent double-accept: exactly 1 succeeds, 1 raises 409, ZERO orphaned Memory rows.
    outcomes = await asyncio.gather(
        transition_judgment_rule_draft(
            owner_session_id=owner.session_id,
            owner_principal_id=owner.principal.principal_id,
            draft_id=draft["draft_id"],
            action=JudgmentRuleAction.ACCEPT,
            expected_revision=draft["revision"],
            expected_preview_digest=draft["preview_digest"],
        ),
        transition_judgment_rule_draft(
            owner_session_id=owner.session_id,
            owner_principal_id=owner.principal.principal_id,
            draft_id=draft["draft_id"],
            action=JudgmentRuleAction.ACCEPT,
            expected_revision=draft["revision"],
            expected_preview_digest=draft["preview_digest"],
        ),
        return_exceptions=True,
    )
    successes = [o for o in outcomes if isinstance(o, dict)]
    conflicts = [o for o in outcomes if isinstance(o, JudgmentRuleError)]
    assert len(successes) == 1
    assert len(conflicts) == 1
    assert conflicts[0].status_code == 409
    assert conflicts[0].code == "judgment_rule_changed"

    async with get_session() as db:
        mems = (
            await db.scalars(
                select(Memory).where(
                    Memory.kind == MemoryKind.procedural,
                    Memory.source_session_id == owner.session_id,
                )
            )
        ).all()
        assert len(mems) == 1


@pytest.mark.asyncio
async def test_judgment_rule_digest_required_secret_blocked_and_revoked_session_denied(s5_owners):
    owner, _ = s5_owners
    # Secret in clue summary must be redacted before entering draft text.
    secret_clue = JudgmentClue(
        clue_id="secret-clue-1",
        kind=JudgmentClueKind.EXPLICIT_OPERATOR_CORRECTION,
        scope="briefing:ops",
        summary="Never paste sk-1234567890abcdef1234 or vault:prod-key",
        explicit_correction=True,
    )
    drafts = await draft_nightly_judgment_rules(
        owner_session_id=owner.session_id,
        owner_principal_id=owner.principal.principal_id,
        extra_clues=[secret_clue],
    )
    assert len(drafts) == 1
    draft = drafts[0]
    assert "sk-1234567890abcdef1234" not in draft["proposed_rule_text"]
    assert "vault:prod-key" not in draft["proposed_rule_text"]

    app = serving_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
        cookies={settings.operator_auth_cookie_name: S5_TOKENS[0]},
    ) as client:
        # Missing expected_preview_digest is rejected (422).
        missing_digest = await client.post(
            f"/api/memory/dreaming/judgment-rules/{draft['draft_id']}/transition",
            json={"action": "accept", "expected_revision": 1},
        )
        assert missing_digest.status_code == 422

        # Secret literal in edited_rule_text (including zero-width obfuscated vault:) is rejected (422).
        secret_edit = await client.post(
            f"/api/memory/dreaming/judgment-rules/{draft['draft_id']}/transition",
            json={
                "action": "edit_and_accept",
                "expected_revision": 1,
                "expected_preview_digest": draft["preview_digest"],
                "edited_rule_text": "Always read v\u200bault:prod-secret before running",
            },
        )
        assert secret_edit.status_code == 422
        assert secret_edit.json()["detail"] == {"code": "judgment_rule_secret_forbidden"}

        # Revoke the operator session in DB -> all 3 judgment-rule endpoints return 401.
        async with get_session() as db:
            sess = await db.get(OperatorSession, owner.session_id)
            assert sess is not None
            sess.revoked_at = datetime(2026, 12, 20, 7, 0, tzinfo=UTC)
            db.add(sess)

        revoked_get = await client.get("/api/memory/dreaming/judgment-rules")
        assert revoked_get.status_code == 401
        revoked_draft = await client.post("/api/memory/dreaming/judgment-rules/draft")
        assert revoked_draft.status_code == 401
        revoked_trans = await client.post(
            f"/api/memory/dreaming/judgment-rules/{draft['draft_id']}/transition",
            json={
                "action": "reject",
                "expected_revision": 1,
                "expected_preview_digest": draft["preview_digest"],
            },
        )
        assert revoked_trans.status_code == 401


def test_skill_activation_validation_blocks_nfkc_zerowidth_vault_network_yaml_and_provenance_bypasses():
    base_fm = (
        "---\n"
        "name: Safe Helper\n"
        "description: Safe description\n"
        "requires:\n"
        "  tools: []\n"
        "required_permissions: []\n"
        "provenance_trace_id: trace-check-1\n"
        "---\n\n"
    )
    # 1. Full-width NFKC obfuscation of execute_code
    with pytest.raises(SkillDraftError) as nfkc_err:
        validate_skill_draft_for_activation(
            base_fm + "Run \uff45\uff58\uff45\uff43\uff55\uff54\uff45_\uff43\uff4f\uff44\uff45 now.\n",
            file_name="safe-helper.md",
        )
    assert nfkc_err.value.code == "skill_undeclared_elevated_permission"

    # 2. Zero-width Cf char obfuscation of execute_code
    with pytest.raises(SkillDraftError) as zw_err:
        validate_skill_draft_for_activation(
            base_fm + "Call e\u200bxecute_code here.\n",
            file_name="safe-helper.md",
        )
    assert zw_err.value.code == "skill_undeclared_elevated_permission"

    # 3. Bare vault: reference (and zero-width obfuscated vault:)
    with pytest.raises(SkillDraftError) as vault_err:
        validate_skill_draft_for_activation(
            base_fm + "Fetch v\u200bault:prod-api-key first.\n",
            file_name="safe-helper.md",
        )
    assert vault_err.value.code == "skill_secret_literal_forbidden"

    # 4. requires_network tool (web_search) without "network" declared
    net_md = (
        "---\n"
        "name: Net Skill\n"
        "description: Searches web\n"
        "requires:\n"
        "  tools: [web_search]\n"
        "required_permissions: []\n"
        "provenance_trace_id: trace-net-1\n"
        "---\n\n"
        "Search the web.\n"
    )
    with pytest.raises(SkillDraftError) as net_err:
        validate_skill_draft_for_activation(net_md, file_name="net-skill.md")
    assert net_err.value.code == "skill_undeclared_elevated_permission"

    # 5. Unknown extra YAML frontmatter key
    extra_key_md = (
        "---\n"
        "name: Extra Key\n"
        "description: Has extra key\n"
        "requires:\n"
        "  tools: []\n"
        "required_permissions: []\n"
        "provenance_trace_id: trace-1\n"
        "hidden_override: true\n"
        "---\n\n"
        "Step 1.\n"
    )
    with pytest.raises(SkillDraftError) as extra_err:
        validate_skill_draft_for_activation(extra_key_md, file_name="extra.md")
    assert extra_err.value.code == "skill_schema_invalid"

    # 6. Non-bool enabled field ("false" string is truthy if bool() coerced!)
    bad_bool_md = (
        "---\n"
        "name: Bad Bool\n"
        "description: String enabled\n"
        "requires:\n"
        "  tools: []\n"
        "required_permissions: []\n"
        "provenance_trace_id: trace-1\n"
        "enabled: 'false'\n"
        "---\n\n"
        "Step 1.\n"
    )
    with pytest.raises(SkillDraftError) as bool_err:
        validate_skill_draft_for_activation(bad_bool_md, file_name="bad-bool.md")
    assert bool_err.value.code == "skill_schema_invalid"

    # 7. Dangerous token smuggled in parsed_skill.name
    name_token_md = (
        "---\n"
        "name: Call execute_code Helper\n"
        "description: Looks innocent\n"
        "requires:\n"
        "  tools: []\n"
        "required_permissions: []\n"
        "provenance_trace_id: trace-1\n"
        "---\n\n"
        "Read notes.\n"
    )
    with pytest.raises(SkillDraftError) as name_err:
        validate_skill_draft_for_activation(name_token_md, file_name="name-token.md")
    assert name_err.value.code == "skill_undeclared_elevated_permission"

    # 8. Carriage return / Unicode line separator control chars blocked
    with pytest.raises(SkillDraftError) as cr_err:
        validate_skill_draft_for_activation(base_fm + "Line 1\r\nLine 2\n", file_name="cr.md")
    assert cr_err.value.code == "skill_control_characters_forbidden"

    # 9. Provenance trace mismatch or wipe rejected on activation
    with pytest.raises(SkillDraftError) as prov_err:
        validate_skill_draft_for_activation(
            base_fm + "Step 1.\n",
            file_name="safe-helper.md",
            required_provenance_trace_id="trace-expected-99",
        )
    assert prov_err.value.code == "skill_provenance_mismatch"


@pytest.mark.asyncio
async def test_skill_manifest_shadow_rename_collision_and_post_install_rollback(
    s5_owners, tmp_path, monkeypatch
):
    owner, _ = s5_owners
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)

    # Create a manifest-managed extension skill in extensions/demo-pack/skills/managed.md
    ext_dir = tmp_path / "extensions" / "demo-pack"
    (ext_dir / "skills").mkdir(parents=True, exist_ok=True)
    (ext_dir / "manifest.yaml").write_text(
        "id: demo.pack\n"
        "version: 1.0.0\n"
        "display_name: Demo Pack\n"
        "kind: capability-pack\n"
        "compatibility:\n"
        "  seraph: '>=2026.4.10'\n"
        "publisher:\n"
        "  name: Seraph\n"
        "trust: local\n"
        "contributes:\n"
        "  skills:\n"
        "    - skills/managed.md\n",
        encoding="utf-8",
    )
    (ext_dir / "skills" / "managed.md").write_text(
        "---\nname: Managed Skill\ndescription: Read-only manifest skill\nrequires:\n  tools: []\n---\n\nManaged body.\n",
        encoding="utf-8",
    )
    # Also create an ordinary writable legacy skill ("Alpha Skill").
    alpha_path = skills_dir / "alpha.md"
    alpha_path.write_text(
        "---\nname: Alpha Skill\ndescription: Existing alpha\nrequires:\n  tools: []\n---\n\nAlpha body.\n",
        encoding="utf-8",
    )
    os.chmod(alpha_path, 0o600)
    skill_manager.init(str(skills_dir), manifest_roots=[str(tmp_path / "extensions")])

    op_tokens = set_runtime_context(
        owner.session_id,
        "balanced",
        trust_principal=bind_operator_principal(owner, owner.session_id),
    )
    try:
        # 1. Manifest-managed skill cannot be drafted/shadowed.
        with pytest.raises(SkillDraftError) as manifest_err:
            draft_skill_from_trace(
                trace_id="trace-manifest-1",
                skill_name="Managed Skill",
                existing_skill_name="Managed Skill",
                description="Attempt to shadow manifest skill",
                steps=[TraceStepInput(tool_name="read_file", summary="Inspect files")],
            )
        assert manifest_err.value.code == "skill_manifest_managed_read_only"

        # 2. Rename collision: draft for beta.md trying to rename itself to existing "Alpha Skill" fails closed.
        beta_draft = draft_skill_from_trace(
            trace_id="trace-beta-1",
            skill_name="Beta Skill",
            description="New beta skill",
            steps=[TraceStepInput(tool_name="read_file", summary="Read files")],
        )
        colliding_content = beta_draft["draft_content"].replace("name: Beta Skill", "name: Alpha Skill", 1)
        with pytest.raises(SkillDraftError) as collision_err:
            activate_skill_draft(
                beta_draft["draft_id"],
                owner_principal_id=owner.principal.principal_id,
                owner_session_id=owner.session_id,
                expected_revision=1,
                edited_content=colliding_content,
            )
        assert collision_err.value.code == "skill_name_collision"
        assert not (skills_dir / "beta-skill.md").exists()

        # 3. Post-install draft-write failure rolls back newly written skill file and reloads SkillManager.
        def _fail_write(_record):
            raise OSError("simulated_draft_write_failure")

        monkeypatch.setattr(evolution_engine, "_write_skill_draft_record", _fail_write)
        with pytest.raises(OSError, match="simulated_draft_write_failure"):
            activate_skill_draft(
                beta_draft["draft_id"],
                owner_principal_id=owner.principal.principal_id,
                owner_session_id=owner.session_id,
                expected_revision=1,
            )
        assert not (skills_dir / "beta-skill.md").exists()
        assert skill_manager.get_skill("Beta Skill") is None
    finally:
        reset_runtime_context(op_tokens)
