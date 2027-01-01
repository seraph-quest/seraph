"""Deterministic tests for P2 personal ops and memory native chat tools."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlmodel import select

from src.approval.runtime import (
    reset_runtime_context,
    reset_runtime_operator,
    set_runtime_context,
    set_runtime_operator,
)
from src.db import engine as db_engine
from src.db.fact_models import MemoryFact, MemoryFactProposal
from src.db.models import (
    CalendarEventBinding,
    CalendarPrepReceipt,
    CalendarReadConsent,
    ForgejoConnection,
    GoogleServiceConnection,
    MailLabelBinding,
    MailMessageBinding,
    MailReadConsent,
    Memory,
    MemoryCategory,
    MemoryEntity,
    MemoryEntityType,
    MemoryKind,
    MemoryStatus,
    OperatorIdentity,
    OperatorSession,
)
from src.extensions.telegram_transport import default_telegram_transport
from src.integrations.gmail_read import GMAIL_SERVICE
from src.native_tools.loader import reload_tools
from src.native_tools.registry import get_tool_metadata
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.tools.calendar_tools import calendar_list_connections, calendar_list_events
from src.tools.forgejo_tools import forgejo_connection_status
from src.tools.mail_tools import mail_list_connections, mail_list_messages
from src.tools.memory_tools import memory_propose_fact, memory_search
from src.tools.policy import get_tool_approval_behavior, get_tool_risk_level, is_tool_allowed
from src.tools.telegram_tools import telegram_queue_message, telegram_status

_ALL_P2_TOOLS = (
    ("memory_search", memory_search),
    ("memory_propose_fact", memory_propose_fact),
    ("mail_list_connections", mail_list_connections),
    ("mail_list_messages", mail_list_messages),
    ("calendar_list_connections", calendar_list_connections),
    ("calendar_list_events", calendar_list_events),
    ("forgejo_connection_status", forgejo_connection_status),
    ("telegram_status", telegram_status),
    ("telegram_queue_message", telegram_queue_message),
)


def _principal(
    principal_id: str = "operator:alice",
    session_id: str = "sess-alice",
    *,
    authenticated: bool = True,
    revoked: bool = False,
    principal_type: PrincipalType = PrincipalType.OPERATOR,
    grants: tuple[AuthorityGrant, ...] = (
        AuthorityGrant.INGRESS,
        AuthorityGrant.CAPABILITY_EXECUTE,
    ),
) -> TrustPrincipal:
    return TrustPrincipal(
        principal_id=principal_id,
        principal_type=principal_type,
        authenticated=authenticated,
        revoked=revoked,
        grants=grants,
        session_id=session_id,
        operator_session_id=session_id,
    )


def _bind(principal: TrustPrincipal | None, operator: object | None = None):
    session_id = principal.session_id if principal is not None else "sess-anon"
    ctx_tokens = set_runtime_context(session_id, "high_risk", trust_principal=principal)
    op_token = set_runtime_operator(operator)
    return ctx_tokens, op_token


def _unbind(tokens) -> None:
    ctx_tokens, op_token = tokens
    reset_runtime_operator(op_token)
    reset_runtime_context(ctx_tokens)


async def _seed_operator_session(
    principal_id: str,
    session_id: str,
    *,
    token_hash: str,
    enroll_identity: bool = True,
) -> str | None:
    now = datetime.now(timezone.utc)
    identity_id: str | None = None
    async with db_engine.get_session() as db:
        if enroll_identity:
            identity = OperatorIdentity()
            db.add(identity)
            await db.flush()
            identity_id = identity.id
        db.add(
            OperatorSession(
                id=session_id,
                principal_id=principal_id,
                token_hash=token_hash,
                operator_identity_id=identity_id,
                idle_expires_at=now + timedelta(hours=1),
                absolute_expires_at=now + timedelta(hours=8),
            )
        )
    return identity_id


def test_p2_tools_discovered_and_metadata_policies_enforced():
    discovered = {tool.name for tool in reload_tools()}
    for name, _ in _ALL_P2_TOOLS:
        assert name in discovered, f"{name} missing from native_tools.loader discovery"
        meta = get_tool_metadata(name)
        assert meta is not None, f"{name} missing from TOOL_METADATA"
        assert meta.get("description")
        assert meta.get("execution_boundaries")

    assert is_tool_allowed("memory_search", "safe")
    assert is_tool_allowed("mail_list_connections", "safe")
    assert is_tool_allowed("calendar_list_events", "safe")
    assert is_tool_allowed("forgejo_connection_status", "safe")
    assert is_tool_allowed("telegram_status", "safe")

    assert not is_tool_allowed("memory_propose_fact", "safe")
    assert is_tool_allowed("memory_propose_fact", "balanced")

    assert not is_tool_allowed("telegram_queue_message", "safe")
    assert not is_tool_allowed("telegram_queue_message", "balanced")
    assert is_tool_allowed("telegram_queue_message", "full")
    assert get_tool_risk_level("telegram_queue_message") == "high"
    assert get_tool_approval_behavior("telegram_queue_message") == "always"


@pytest.mark.parametrize(
    "name,fn",
    _ALL_P2_TOOLS,
)
def test_p2_tools_fail_closed_without_capability_execute_operator(db, name, fn):
    def invoke():
        if name == "memory_search":
            return fn(query="roadmap")
        if name == "memory_propose_fact":
            return fn(entity_id="ent-1", predicate="note", value_text="likes espresso")
        if name == "telegram_queue_message":
            return fn(content="hello")
        return fn()

    # Missing principal
    tokens = _bind(None)
    try:
        with pytest.raises(PermissionError):
            invoke()
    finally:
        _unbind(tokens)

    # Operator missing CAPABILITY_EXECUTE grant
    tokens = _bind(_principal(grants=(AuthorityGrant.INGRESS,)))
    try:
        with pytest.raises(PermissionError):
            invoke()
    finally:
        _unbind(tokens)

    # Revoked principal
    tokens = _bind(_principal(revoked=True))
    try:
        with pytest.raises(PermissionError):
            invoke()
    finally:
        _unbind(tokens)

    # Missing operator_session_id fails closed
    no_op_session = TrustPrincipal(
        principal_id="operator:alice",
        principal_type=PrincipalType.OPERATOR,
        authenticated=True,
        grants=(AuthorityGrant.INGRESS, AuthorityGrant.CAPABILITY_EXECUTE),
        session_id="sess-alice",
        operator_session_id="",
    )
    tokens = _bind(no_op_session)
    try:
        with pytest.raises(PermissionError):
            invoke()
    finally:
        _unbind(tokens)

    # Conversation session mismatch fails closed
    mismatch_principal = _principal("operator:alice", "sess-alice")
    ctx_tokens = set_runtime_context("sess-other", "high_risk", trust_principal=mismatch_principal)
    op_token = set_runtime_operator(None)
    try:
        with pytest.raises(PermissionError):
            invoke()
    finally:
        _unbind((ctx_tokens, op_token))

    # Non-operator principal
    tokens = _bind(_principal(principal_type=PrincipalType.SERVICE))
    try:
        with pytest.raises(PermissionError):
            invoke()
    finally:
        _unbind(tokens)


@pytest.mark.asyncio
async def test_personal_ops_tools_reject_revoked_expired_and_replaced_sessions(db):
    now = datetime.now(timezone.utc)
    async with db_engine.get_session() as session:
        session.add(
            OperatorSession(
                id="sess-revoked",
                principal_id="operator:alice-rev",
                token_hash="tok-rev",
                revoked_at=now - timedelta(minutes=1),
                idle_expires_at=now + timedelta(hours=1),
                absolute_expires_at=now + timedelta(hours=8),
            )
        )
        session.add(
            OperatorSession(
                id="sess-expired",
                principal_id="operator:alice-exp",
                token_hash="tok-exp",
                idle_expires_at=now - timedelta(minutes=1),
                absolute_expires_at=now + timedelta(hours=8),
            )
        )
        session.add(
            OperatorSession(
                id="sess-replaced",
                principal_id="operator:alice-rep",
                token_hash="tok-rep",
                replaced_by_id="sess-new",
                idle_expires_at=now + timedelta(hours=1),
                absolute_expires_at=now + timedelta(hours=8),
            )
        )

    for dead_principal, dead_session in (
        ("operator:alice-rev", "sess-revoked"),
        ("operator:alice-exp", "sess-expired"),
        ("operator:alice-rep", "sess-replaced"),
    ):
        tokens = _bind(_principal(dead_principal, dead_session))
        try:
            for name, fn in (
                ("memory_search", lambda: memory_search(query="briefings")),
                ("memory_propose_fact", lambda: memory_propose_fact(entity_id="ent-1", predicate="note", value_text="hi")),
                ("mail_list_connections", mail_list_connections),
                ("mail_list_messages", mail_list_messages),
                ("calendar_list_connections", calendar_list_connections),
                ("calendar_list_events", calendar_list_events),
                ("telegram_status", telegram_status),
            ):
                with pytest.raises(PermissionError, match="session"):
                    fn()
        finally:
            _unbind(tokens)


@pytest.mark.asyncio
async def test_memory_search_and_propose_fact_respect_review_boundary(db):
    now = datetime.now(timezone.utc)
    await _seed_operator_session("operator:alice", "sess-alice", token_hash="tok-alice", enroll_identity=True)
    async with db_engine.get_session() as session:
        entity = MemoryEntity(
            id="ent-alice",
            canonical_key="person:alice",
            canonical_name="Alice",
            entity_type=MemoryEntityType.person,
        )
        mem = Memory(
            content="Alice prefers concise morning briefings about distributed systems.",
            summary="Prefers concise morning briefings",
            category=MemoryCategory.preference,
            kind=MemoryKind.fact,
            status=MemoryStatus.active,
            source_session_id="sess-alice",
            last_confirmed_at=now,
        )
        session.add(entity)
        session.add(mem)
        alice_session = await session.get(OperatorSession, "sess-alice")
        assert alice_session is not None and alice_session.operator_identity_id is not None
        from src.db.fact_models import MemoryEntityAnchor
        session.add(
            MemoryEntityAnchor(
                owner_identity_id=alice_session.operator_identity_id,
                entity_id=entity.id,
                entity_type=entity.entity_type.value,
                canonical_key=entity.canonical_key,
                display_name=entity.canonical_name,
            )
        )

    tokens = _bind(_principal("operator:alice", "sess-alice"))
    try:
        # Invalid empty query refused
        invalid = json.loads(memory_search(query="   "))
        assert invalid["status"] == "refused"

        # Hybrid search returns seeded memory
        found = json.loads(memory_search(query="concise morning briefings", limit=5))
        assert found["status"] == "ok"
        assert found["count"] >= 1
        assert any("briefings" in hit["text"].lower() for hit in found["hits"])

        # Unknown predicate refused
        bad_pred = json.loads(memory_propose_fact(entity_id="ent-alice", predicate="favorite_color", value_text="blue"))
        assert bad_pred["status"] == "refused"
        assert bad_pred["reason"] == "fact_predicate_unknown"

        # Partial source pair refused
        partial_src = json.loads(
            memory_propose_fact(
                entity_id="ent-alice",
                predicate="prefers",
                value_text="Concise briefs",
                source_excerpt="Concise briefs please",
            )
        )
        assert partial_src["status"] == "refused"
        assert partial_src["reason"] == "fact_source_pair_required"

        # Valid operator proposal creates proposed row ONLY (never active fact)
        proposed = json.loads(
            memory_propose_fact(
                entity_id="ent-alice",
                predicate="prefers",
                value_text="Concise morning briefings",
            )
        )
        assert proposed["status"] == "ok"
        assert proposed["state"] == "proposed"
        assert proposed["memory_status"] == "proposal_only"
    finally:
        _unbind(tokens)

    async with db_engine.get_session() as session:
        proposals = (await session.execute(select(MemoryFactProposal))).scalars().all()
        facts = (await session.execute(select(MemoryFact))).scalars().all()
        assert len(proposals) == 1
        assert proposals[0].status == "proposed"
        assert facts == []


@pytest.mark.asyncio
async def test_mail_tools_enforce_owner_isolation_consent_and_no_ciphertext_leak(db):
    now = datetime.now(timezone.utc)
    await _seed_operator_session("operator:alice", "sess-alice", token_hash="tok-mail-alice", enroll_identity=True)
    async with db_engine.get_session() as session:
        alice_conn = GoogleServiceConnection(
            connection_id="mail-alice",
            owner_principal_id="operator:alice",
            owner_session_id="sess-alice",
            service=GMAIL_SERVICE,
            label="Alice Gmail",
            vault_secret_key="vault:mail-alice",
            revision=2,
            state="active",
        )
        bob_conn = GoogleServiceConnection(
            connection_id="mail-bob",
            owner_principal_id="operator:bob",
            owner_session_id="sess-bob",
            service=GMAIL_SERVICE,
            label="Bob Gmail",
            vault_secret_key="vault:mail-bob",
            state="active",
        )
        session.add(alice_conn)
        session.add(bob_conn)
        session.add(
            MailLabelBinding(
                label_id="lbl-1",
                owner_principal_id="operator:alice",
                owner_session_id="sess-alice",
                connection_id="mail-alice",
                connection_revision=2,
                provider_label_id_ciphertext="ENC_LABEL_SECRET",
                provider_label_digest="lbl-digest-1",
                label_name="Important",
                state="active",
            )
        )
        session.add(
            MailLabelBinding(
                label_id="lbl-stale",
                owner_principal_id="operator:alice",
                owner_session_id="sess-alice",
                connection_id="mail-alice",
                connection_revision=1,
                provider_label_id_ciphertext="ENC_LABEL_STALE",
                provider_label_digest="lbl-digest-stale",
                label_name="OldRev",
                state="active",
            )
        )
        session.add(
            MailMessageBinding(
                message_binding_id="msg-alice-1",
                owner_principal_id="operator:alice",
                owner_session_id="sess-alice",
                connection_id="mail-alice",
                source_consent_id="mc-alice",
                provider_message_id_ciphertext="ENC_MSG_SECRET_ALICE",
                provider_thread_id_ciphertext="ENC_THR_SECRET_ALICE",
                message_key="mkey-alice-1",
                thread_key="tkey-alice-1",
                received_at=now,
                fetched_at=now,
                status="present",
            )
        )
        session.add(
            MailMessageBinding(
                message_binding_id="msg-alice-redacted",
                owner_principal_id="operator:alice",
                owner_session_id="sess-alice",
                connection_id="mail-alice",
                source_consent_id="mc-alice",
                provider_message_id_ciphertext="ENC_MSG_REDACTED",
                provider_thread_id_ciphertext="ENC_THR_REDACTED",
                message_key="mkey-alice-redacted",
                thread_key="tkey-alice-redacted",
                received_at=now,
                fetched_at=now,
                status="redacted",
            )
        )
        session.add(
            MailMessageBinding(
                message_binding_id="msg-alice-old-consent",
                owner_principal_id="operator:alice",
                owner_session_id="sess-alice",
                connection_id="mail-alice",
                source_consent_id="mc-revoked",
                provider_message_id_ciphertext="ENC_MSG_OLD",
                provider_thread_id_ciphertext="ENC_THR_OLD",
                message_key="mkey-alice-old",
                thread_key="tkey-alice-old",
                received_at=now,
                fetched_at=now,
                status="present",
            )
        )
        session.add(
            MailMessageBinding(
                message_binding_id="msg-bob-1",
                owner_principal_id="operator:bob",
                owner_session_id="sess-bob",
                connection_id="mail-bob",
                source_consent_id="mc-bob",
                provider_message_id_ciphertext="ENC_MSG_SECRET_BOB",
                provider_thread_id_ciphertext="ENC_THR_SECRET_BOB",
                message_key="mkey-bob-1",
                thread_key="tkey-bob-1",
                received_at=now,
                fetched_at=now,
                status="present",
            )
        )

    tokens = _bind(_principal("operator:alice", "sess-alice"))
    try:
        # Before consent, list_messages fails closed
        refused = json.loads(mail_list_messages())
        assert refused["status"] == "refused"
        assert refused["reason"] == "mail_read_consent_required"

        # Add one expired (still state='active') consent + one live consent
        async with db_engine.get_session() as session:
            session.add(
                MailReadConsent(
                    consent_id="mc-revoked",
                    owner_principal_id="operator:alice",
                    owner_session_id="sess-alice",
                    connection_id="mail-alice",
                    goal_id="goal-1",
                    source_read_allowed=True,
                    expires_at=now - timedelta(minutes=5),
                    state="active",
                )
            )
            session.add(
                MailReadConsent(
                    consent_id="mc-alice",
                    owner_principal_id="operator:alice",
                    owner_session_id="sess-alice",
                    connection_id="mail-alice",
                    goal_id="goal-1",
                    source_read_allowed=True,
                    expires_at=now + timedelta(hours=2),
                    state="active",
                )
            )

        conns_raw = mail_list_connections()
        conns = json.loads(conns_raw)
        assert conns["status"] == "ok"
        assert conns["count"] == 1
        assert conns["connections"][0]["connection_id"] == "mail-alice"
        assert conns["connections"][0]["active_label_count"] == 1
        assert conns["connections"][0]["active_read_consent_count"] == 1
        assert "vault:mail-alice" not in conns_raw
        assert "mail-bob" not in conns_raw

        msgs_raw = mail_list_messages(limit=10)
        msgs = json.loads(msgs_raw)
        assert msgs["status"] == "ok"
        assert msgs["count"] == 1
        assert msgs["messages"][0]["message_binding_id"] == "msg-alice-1"
        assert "msg-alice-redacted" not in msgs_raw
        assert "msg-alice-old-consent" not in msgs_raw
        assert "ENC_MSG_SECRET" not in msgs_raw
        assert "ENC_THR_SECRET" not in msgs_raw
        assert "msg-bob-1" not in msgs_raw
    finally:
        _unbind(tokens)


@pytest.mark.asyncio
async def test_calendar_tools_enforce_owner_isolation_consent_and_no_private_leak(db):
    now = datetime.now(timezone.utc)
    await _seed_operator_session("operator:alice", "sess-alice", token_hash="tok-cal-alice", enroll_identity=True)
    async with db_engine.get_session() as session:
        session.add(
            GoogleServiceConnection(
                connection_id="cal-alice",
                owner_principal_id="operator:alice",
                owner_session_id="sess-alice",
                service="calendar_readonly",
                label="Alice Calendar",
                vault_secret_key="vault:cal-alice",
                state="active",
            )
        )
        session.add(
            CalendarEventBinding(
                event_binding_id="evt-alice-1",
                owner_principal_id="operator:alice",
                owner_session_id="sess-alice",
                connection_id="cal-alice",
                consent_id="cc-alice",
                calendar_id_private="PRIVATE_CAL_ID",
                provider_event_id_private="PRIVATE_EVENT_ID",
                recurrence_identity_private="PRIVATE_REC_ID",
                provider_identity_digest="digest-1",
                event_key="ekey-1",
                event_revision="rev-1",
                fetched_at=now,
                state="selected",
            )
        )
        session.add(
            CalendarEventBinding(
                event_binding_id="evt-alice-old-consent",
                owner_principal_id="operator:alice",
                owner_session_id="sess-alice",
                connection_id="cal-alice",
                consent_id="cc-expired",
                calendar_id_private="PRIVATE_CAL_OLD",
                provider_event_id_private="PRIVATE_EVT_OLD",
                recurrence_identity_private="PRIVATE_REC_OLD",
                provider_identity_digest="digest-old",
                event_key="ekey-old",
                event_revision="rev-1",
                fetched_at=now,
                state="selected",
            )
        )
        # Ensure UUID ordering intentionally conflicts with timestamp ordering!
        session.add(
            CalendarPrepReceipt(
                receipt_id="zzzz-older-failed",
                owner_principal_id="operator:alice",
                owner_session_id="sess-alice",
                task_id="task-1",
                attempt_id="att-1",
                durable_job_id="job-1",
                goal_id="goal-1",
                connection_id="cal-alice",
                consent_id="cc-alice",
                event_binding_id="evt-alice-1",
                status="failed",
                created_at=now - timedelta(minutes=10),
            )
        )
        session.add(
            CalendarPrepReceipt(
                receipt_id="0000-newer-completed",
                owner_principal_id="operator:alice",
                owner_session_id="sess-alice",
                task_id="task-1",
                attempt_id="att-2",
                durable_job_id="job-2",
                goal_id="goal-1",
                connection_id="cal-alice",
                consent_id="cc-alice",
                event_binding_id="evt-alice-1",
                status="completed",
                created_at=now - timedelta(minutes=1),
            )
        )

    tokens = _bind(_principal("operator:alice", "sess-alice"))
    try:
        refused = json.loads(calendar_list_events())
        assert refused["status"] == "refused"
        assert refused["reason"] == "calendar_read_consent_required"

        async with db_engine.get_session() as session:
            session.add(
                CalendarReadConsent(
                    consent_id="cc-expired",
                    owner_principal_id="operator:alice",
                    owner_session_id="sess-alice",
                    connection_id="cal-alice",
                    goal_id="goal-1",
                    expires_at=now - timedelta(minutes=5),
                    state="active",
                )
            )
            session.add(
                CalendarReadConsent(
                    consent_id="cc-alice",
                    owner_principal_id="operator:alice",
                    owner_session_id="sess-alice",
                    connection_id="cal-alice",
                    goal_id="goal-1",
                    expires_at=now + timedelta(hours=2),
                    state="active",
                )
            )

        conns = json.loads(calendar_list_connections())
        assert conns["status"] == "ok"
        assert conns["count"] == 1
        assert conns["connections"][0]["active_read_consent_count"] == 1

        evts_raw = calendar_list_events(limit=10)
        evts = json.loads(evts_raw)
        assert evts["status"] == "ok"
        assert evts["count"] == 1
        assert evts["events"][0]["event_binding_id"] == "evt-alice-1"
        assert evts["events"][0]["latest_prep_status"] == "completed"
        assert "evt-alice-old-consent" not in evts_raw
        assert "PRIVATE_CAL_ID" not in evts_raw
        assert "PRIVATE_EVENT_ID" not in evts_raw
        assert "PRIVATE_REC_ID" not in evts_raw
    finally:
        _unbind(tokens)


@pytest.mark.asyncio
async def test_forgejo_connection_status_uses_real_operator_root(db):
    await _seed_operator_session("operator:alice", "sess-alice", token_hash="tok-hash-alice", enroll_identity=True)
    principal = _principal("operator:alice", "sess-alice")

    # Without runtime operator token hash, fails closed
    tokens = _bind(principal, operator=None)
    try:
        missing_root = json.loads(forgejo_connection_status())
        assert missing_root["status"] == "refused"
        assert missing_root["reason"] == "forgejo_original_authenticated_root_inactive"
    finally:
        _unbind(tokens)

    # With valid operator root, reports unconfigured cleanly
    tokens = _bind(principal, operator=SimpleNamespace(_token_hash="tok-hash-alice"))
    try:
        unconfigured = json.loads(forgejo_connection_status())
        assert unconfigured["status"] == "ok"
        assert unconfigured["configured"] is False

        async with db_engine.get_session() as session:
            session.add(
                ForgejoConnection(
                    owner_principal_id="operator:alice",
                    owner_session_id="sess-alice",
                    state="active",
                    provider_login="alice",
                    credential_vault_key="secret:forgejo-cred",
                    read_consent_granted_at=datetime.now(timezone.utc),
                )
            )

        raw = forgejo_connection_status()
        connected = json.loads(raw)
        assert connected["status"] == "ok"
        assert connected["configured"] is True
        assert connected["state"] == "active"
        assert connected["provider_login"] == "alice"
        assert connected["read_consent_active"] is True
        assert "secret:forgejo-cred" not in raw
    finally:
        _unbind(tokens)


@pytest.mark.asyncio
async def test_telegram_status_and_queue_message(db):
    principal_id = "operator:root:alice-p2-test"
    await _seed_operator_session(principal_id, "sess-alice", token_hash="tok-hash-alice", enroll_identity=True)
    principal = _principal(principal_id, "sess-alice")
    tokens = _bind(principal)
    try:
        initial = json.loads(telegram_status())
        assert initial["status"] == "ok"
        assert initial["configured"] is False
        assert initial["pairing_state"] == "unpaired"

        # Queueing while unpaired fails closed
        refused = json.loads(telegram_queue_message(content="Ping operator"))
        assert refused["status"] == "refused"

        # Pair operator cleanly using transport owner seam
        await default_telegram_transport.pair(
            owner_principal_id=principal_id,
            operator_session_id="sess-alice",
            operator_id=42,
            chat_id=9001,
            token="12345:test-token-never-leaked",
        )
        await default_telegram_transport.grant_consent(
            owner_principal_id=principal_id,
            operator_session_id="sess-alice",
            boundary="telegram_transit",
        )

        queued = json.loads(telegram_queue_message(content="Ping operator", idempotency_key="p2-test-key-1"))
        assert queued["status"] == "ok", queued
        assert queued["outbox_id"]

        status_raw = telegram_status()
        status = json.loads(status_raw)
        assert status["status"] == "ok"
        assert status["configured"] is True
        assert status["pairing_state"] == "active"
        assert len(status["recent_outbox"]) == 1
        assert "test-token-never-leaked" not in status_raw
        assert "token_fingerprint" not in status_raw
    finally:
        _unbind(tokens)
