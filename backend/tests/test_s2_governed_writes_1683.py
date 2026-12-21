"""Release 3 S2 (#1683) tests: ADR-044 grant scoping, Slack/M365 writes, chat write bus, 422 redaction, quiet-hours triage."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, Field

from config.settings import settings
from src.agent.session import session_manager
from src.app import create_app
from src.approval.grant_scopes import (
    CLOSED_SESSION_LOW_RISK_ACTIONS,
    NON_RELAXABLE_WRITE_ACTIONS,
    GrantScope,
    GrantScopeError,
    LowRiskActionKind,
    SessionLowRiskGrantStore,
    WriteRiskTier,
    append_bounded_local_note,
    classify_write_risk_tier,
    required_grant_scope,
    reset_session_low_risk_grant_store,
    session_low_risk_grant_store,
)
from src.approval.metadata import approval_wire_metadata
from src.approval.repository import GOVERNED_WRITE_TOOL, approval_repository
from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.auth.service import revoke_session
from src.connectors.connections import begin_connect, finish_connect
from src.connectors.grants import create_grant
from src.connectors.m365_provider import (
    M365ConnectorProvider,
    load_m365_manifest,
    load_m365_write_manifest,
    m365_oauth_endpoints,
    m365_write_manifest_bytes,
)
from src.connectors.manifest import (
    NATIVE_CONNECTOR_PROVIDERS,
    ConnectorProviderEntry,
    registered_connector_providers,
)
from src.connectors.runtime import CONNECTOR_RUNTIMES, ConnectorRuntimeEntry, runtime_for
from src.connectors.sdk import (
    ConnectorBinding,
    ConnectorRefused,
    ConnectorRequest,
    ConnectorResponse,
    OAuthEndpoints,
    resolve_binding,
)
from src.connectors.sender import DraftRequest, create_draft, draft_payload, readback_send, send_draft
from src.connectors.slack_provider import (
    SlackConnectorProvider,
    load_slack_manifest,
    load_slack_write_manifest,
    slack_write_manifest_bytes,
)
from src.connectors.store import ConnectorOwner
from src.connectors.write_contract import (
    CONNECTOR_WRITE_CONTRACTS,
    MAX_PREVIEW_CHARS,
    ActionApprovalCard,
    ConnectorWriteActionKind,
    ConnectorWriteContract,
    GovernedWriteExecutionReceipt,
    WriteAdapterKind,
    execute_existing_owner_write,
    get_write_contract,
)
from src.db.engine import get_session
from src.db.models import ApprovalRequest, ConnectorEvidence, OperatorSession
from src.native_tools.loader import discover_tools
from src.native_tools.registry import TOOL_METADATA
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.tools.governed_write_tools import (
    StagedGovernedDraft,
    draft_external_action_async,
    execute_approved_action_async,
    governed_draft_store,
    list_pending_action_cards_async,
    set_governed_write_executor,
)
from src.tools.policy import get_tool_approval_behavior, get_tool_risk_level
from src.work_board.triage import (
    QuietHoursPolicy,
    TriageDisposition,
    TriageSourceConnector,
    TriageUrgency,
    ingest_connector_triage_items,
)
from tests.support.clock import fake_clock, use_fake_clock  # noqa: F401 - fixture
from tests.support.network import deny_sockets  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("deny_sockets")


class _SensitiveValidationPayload(BaseModel):
    count: int = Field(ge=1)
    secret_text: str = Field(min_length=5)
    approval_token: str = Field(pattern=r"^[a-z0-9]+$")


class _NestedSensitivePayload(BaseModel):
    policy: QuietHoursPolicy
    nested: dict[str, list[int]]


# ------------------------------------------------------------------ 1. ADR-044 grant scoping


def test_adr044_session_low_risk_grant_closed_allowlist_and_non_relaxation(tmp_path: Path, fake_clock) -> None:
    store = SessionLowRiskGrantStore()
    vault_root = tmp_path / "notes_vault"
    vault_root.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("outside", encoding="utf-8")
    symlink_note = vault_root / "escape.md"
    symlink_note.symlink_to(outside)

    # Closed allowlist has strictly 2 items.
    assert CLOSED_SESSION_LOW_RISK_ACTIONS == frozenset(
        {LowRiskActionKind.LOCAL_UNSENT_DRAFT, LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND}
    )

    # Requires explicit operator opt-in.
    with pytest.raises(GrantScopeError) as exc:
        store.grant_session(
            owner_principal_id="op-1",
            operator_session_id="sess-1",
            allowed_actions=[LowRiskActionKind.LOCAL_UNSENT_DRAFT],
            explicit_operator_opt_in=False,
        )
    assert exc.value.code == "session_grant_opt_in_required"

    # BOUNDED_LOCAL_NOTE_APPEND requires explicit absolute existing note_vault_root.
    with pytest.raises(GrantScopeError) as exc:
        store.grant_session(
            owner_principal_id="op-1",
            operator_session_id="sess-1",
            allowed_actions=[LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND],
            explicit_operator_opt_in=True,
            note_vault_root=None,
        )
    assert exc.value.code == "session_grant_note_root_required"

    # Float rejection on max_append_bytes and append_bytes (strict type(x) is int).
    with pytest.raises(GrantScopeError) as exc:
        store.grant_session(
            owner_principal_id="op-1",
            operator_session_id="sess-1",
            allowed_actions=[LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND],
            explicit_operator_opt_in=True,
            note_vault_root=vault_root,
            max_append_bytes=128.5,  # type: ignore[arg-type]
        )
    assert exc.value.code == "session_grant_append_limit_invalid"

    # Every non-relaxable exclusion fails closed at grant creation time.
    for excluded in sorted(NON_RELAXABLE_WRITE_ACTIONS):
        with pytest.raises(GrantScopeError) as exc:
            store.grant_session(
                owner_principal_id="op-1",
                operator_session_id="sess-1",
                allowed_actions=[excluded],
                explicit_operator_opt_in=True,
            )
        assert exc.value.code == "session_grant_not_allowed", excluded
        tier = classify_write_risk_tier(excluded)
        assert tier in {WriteRiskTier.EXTERNAL_MUTATION, WriteRiskTier.DESTRUCTIVE}
        assert required_grant_scope(tier, excluded) is GrantScope.EXACT_PAYLOAD_ONCE

    # Activate opt-in grant for both closed actions.
    grant = store.grant_session(
        owner_principal_id="op-1",
        operator_session_id="sess-1",
        allowed_actions=[
            LowRiskActionKind.LOCAL_UNSENT_DRAFT,
            LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND,
        ],
        explicit_operator_opt_in=True,
        note_vault_root=vault_root,
        max_append_bytes=256,
    )
    assert grant.granted_at == fake_clock.now(timezone.utc)

    # Allowed: local unsent draft.
    draft_decision = store.evaluate(
        owner_principal_id="op-1",
        operator_session_id="sess-1",
        action_kind=LowRiskActionKind.LOCAL_UNSENT_DRAFT,
    )
    assert draft_decision.allowed is True
    assert draft_decision.grant_scope is GrantScope.SESSION_LOW_RISK
    assert draft_decision.risk_tier is WriteRiskTier.LOW_RISK_REVERSIBLE

    # Allowed: bounded local note append strictly inside note_vault_root.
    note_ok = store.evaluate(
        owner_principal_id="op-1",
        operator_session_id="sess-1",
        action_kind=LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND,
        target_path=vault_root / "daily.md",
        append_bytes=64,
    )
    assert note_ok.allowed is True

    # Refused: traversal, outside path, symlink escape, oversized append, zero bytes, float bytes.
    for bad_path, size, expected_reason in (
        (outside, 32, "session_grant_path_outside_root"),
        (vault_root / ".." / "outside.md", 32, "session_grant_path_outside_root"),
        (symlink_note, 32, "session_grant_path_outside_root"),
        (vault_root, 32, "session_grant_path_outside_root"),
        (vault_root / "daily.md", 257, "session_grant_append_too_large"),
        (vault_root / "daily.md", 0, "session_grant_append_too_large"),
        (vault_root / "daily.md", 12.5, "session_grant_append_too_large"),  # type: ignore[arg-type]
    ):
        denied = store.evaluate(
            owner_principal_id="op-1",
            operator_session_id="sess-1",
            action_kind=LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND,
            target_path=bad_path,
            append_bytes=size,
        )
        assert denied.allowed is False
        assert denied.grant_scope is GrantScope.EXACT_PAYLOAD_ONCE
        assert denied.reason == expected_reason

    # Every excluded action still fails closed even while session grant is active.
    for excluded in sorted(NON_RELAXABLE_WRITE_ACTIONS):
        decision = store.evaluate(
            owner_principal_id="op-1",
            operator_session_id="sess-1",
            action_kind=excluded,
        )
        assert decision.allowed is False
        assert decision.grant_scope is GrantScope.EXACT_PAYLOAD_ONCE
        assert decision.reason == "action_requires_exact_payload_approval"

    # Cross-session isolation.
    other_session = store.evaluate(
        owner_principal_id="op-1",
        operator_session_id="sess-2",
        action_kind=LowRiskActionKind.LOCAL_UNSENT_DRAFT,
    )
    assert other_session.allowed is False
    assert other_session.reason == "session_low_risk_grant_not_active"

    # Automatic expiry on session end, explicit revoke, and restart/reset.
    assert store.end_session("sess-1") == 1
    assert store.get_active_grant("op-1", "sess-1") is None
    after_end = store.evaluate(
        owner_principal_id="op-1",
        operator_session_id="sess-1",
        action_kind=LowRiskActionKind.LOCAL_UNSENT_DRAFT,
    )
    assert after_end.allowed is False

    session_low_risk_grant_store.grant_session(
        owner_principal_id="op-1",
        operator_session_id="sess-restart",
        allowed_actions=[LowRiskActionKind.LOCAL_UNSENT_DRAFT],
        explicit_operator_opt_in=True,
    )
    assert session_low_risk_grant_store.get_active_grant("op-1", "sess-restart") is not None
    reset_session_low_risk_grant_store()
    assert session_low_risk_grant_store.get_active_grant("op-1", "sess-restart") is None

    # Approval wire metadata projects valid grant_scope / risk_tier and drops unknown ones.
    wire = approval_wire_metadata(
        {
            "grant_scope": GrantScope.EXACT_PAYLOAD_ONCE.value,
            "risk_tier": WriteRiskTier.EXTERNAL_MUTATION.value,
        }
    )
    assert wire["grant_scope"] == "exact_payload_once"
    assert wire["risk_tier"] == "external_mutation"
    bad_wire = approval_wire_metadata({"grant_scope": "wildcard_all", "risk_tier": "none"})
    assert "grant_scope" not in bad_wire and "risk_tier" not in bad_wire


@pytest.mark.asyncio
async def test_session_low_risk_expiry_hooks_and_toctou_safe_note_append(db, tmp_path: Path, fake_clock) -> None:
    vault_root = tmp_path / "vault"
    sub_dir = vault_root / "journal"
    sub_dir.mkdir(parents=True)
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    outside_file = outside_dir / "secret.md"
    outside_file.write_text("do-not-touch\n", encoding="utf-8")

    # Leaf & directory symlinks pointing outside root AND symlinks pointing inside root (tests O_NOFOLLOW directly!).
    leaf_link = vault_root / "leaf_escape.md"
    leaf_link.symlink_to(outside_file)
    dir_link = vault_root / "linked_dir"
    dir_link.symlink_to(outside_dir)
    in_vault_leaf_link = vault_root / "in_vault_leaf_link.md"
    in_vault_leaf_link.symlink_to(sub_dir / "today.md")
    in_vault_dir_link = vault_root / "in_vault_dir_link"
    in_vault_dir_link.symlink_to(sub_dir)

    store = SessionLowRiskGrantStore()
    store.grant_session(
        owner_principal_id="op-note",
        operator_session_id="sess-note",
        allowed_actions=[LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND],
        explicit_operator_opt_in=True,
        note_vault_root=vault_root,
        max_append_bytes=64,
    )

    # Regular note append inside nested subdirectory succeeds atomically.
    written = append_bounded_local_note(
        owner_principal_id="op-note",
        operator_session_id="sess-note",
        relative_note_path="journal/today.md",
        content="- Release 3 check\n",
        store=store,
    )
    assert written["bytes_appended"] == len(b"- Release 3 check\n")
    assert written["relative_path"] == "journal/today.md"
    assert (sub_dir / "today.md").read_text(encoding="utf-8") == "- Release 3 check\n"

    # Rejects outside-root and in-vault symlinks, traversal, absolute path, oversized write.
    for bad_rel, content, expected_code in (
        ("leaf_escape.md", "boom\n", "session_grant_path_outside_root"),
        ("linked_dir/secret.md", "boom\n", "session_grant_path_outside_root"),
        ("in_vault_leaf_link.md", "boom\n", "session_grant_path_outside_root"),
        ("in_vault_dir_link/today.md", "boom\n", "session_grant_symlink_or_path_refused"),
        ("../outside_dir/secret.md", "boom\n", "session_grant_path_outside_root"),
        (str(outside_file), "boom\n", "session_grant_path_outside_root"),
        ("journal/today.md", "x" * 65, "session_grant_append_too_large"),
        ("journal/today.md", "", "session_grant_append_too_large"),
    ):
        with pytest.raises(GrantScopeError) as exc:
            append_bounded_local_note(
                owner_principal_id="op-note",
                operator_session_id="sess-note",
                relative_note_path=bad_rel,
                content=content,
                store=store,
            )
        assert exc.value.code == expected_code, bad_rel

    # Simulated TOCTOU symlink race AFTER evaluate() passes -> kernel O_NOFOLLOW still refuses atomically!
    raced_note = vault_root / "raced.md"
    raced_note.write_text("clean\n", encoding="utf-8")
    real_evaluate = store.evaluate

    def _toctou_swap_evaluate(*args, **kwargs):
        decision = real_evaluate(*args, **kwargs)
        if raced_note.exists() and not raced_note.is_symlink():
            raced_note.unlink()
            raced_note.symlink_to(outside_file)
        return decision

    store.evaluate = _toctou_swap_evaluate  # type: ignore[method-assign]
    try:
        with pytest.raises(GrantScopeError) as race_exc:
            append_bounded_local_note(
                owner_principal_id="op-note",
                operator_session_id="sess-note",
                relative_note_path="raced.md",
                content="raced-write\n",
                store=store,
            )
        assert race_exc.value.code == "session_grant_symlink_or_path_refused"
    finally:
        store.evaluate = real_evaluate  # type: ignore[method-assign]
    assert outside_file.read_text(encoding="utf-8") == "do-not-touch\n"

    # Automatic expiry wired into auth.service.revoke_session and agent.session.delete_session.
    now = fake_clock.now(timezone.utc)
    await _seed_live_operator_session("op-auth-rev", "sess-auth-rev", now)
    session_low_risk_grant_store.grant_session(
        owner_principal_id="op-auth-rev",
        operator_session_id="sess-auth-rev",
        allowed_actions=[LowRiskActionKind.LOCAL_UNSENT_DRAFT],
        explicit_operator_opt_in=True,
    )
    assert session_low_risk_grant_store.get_active_grant("op-auth-rev", "sess-auth-rev") is not None
    await revoke_session("sess-auth-rev")
    assert session_low_risk_grant_store.get_active_grant("op-auth-rev", "sess-auth-rev") is None

    chat_sess = await session_manager.get_or_create("sess-chat-del")
    session_low_risk_grant_store.grant_session(
        owner_principal_id="op-chat-del",
        operator_session_id=chat_sess.id,
        allowed_actions=[LowRiskActionKind.LOCAL_UNSENT_DRAFT],
        explicit_operator_opt_in=True,
    )
    assert session_low_risk_grant_store.get_active_grant("op-chat-del", chat_sess.id) is not None
    assert await session_manager.delete(chat_sess.id) is True
    assert session_low_risk_grant_store.get_active_grant("op-chat-del", chat_sess.id) is None


# ------------------------------------------------------------------ 2. Slack & M365 registration + SDK write flows


def test_slack_and_m365_registration_and_settings_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "slack" in NATIVE_CONNECTOR_PROVIDERS
    assert "m365" in NATIVE_CONNECTOR_PROVIDERS
    assert NATIVE_CONNECTOR_PROVIDERS["slack"].default_enabled is False
    assert NATIVE_CONNECTOR_PROVIDERS["m365"].default_enabled is False

    all_providers = registered_connector_providers()
    assert {"gmail", "google_calendar", "github", "forgejo", "slack", "m365"} <= set(all_providers)

    assert "slack" in CONNECTOR_RUNTIMES
    assert "m365" in CONNECTOR_RUNTIMES
    assert runtime_for("slack").provider is SlackConnectorProvider
    assert runtime_for("m365").provider is M365ConnectorProvider

    # Fail-closed without a booted/pinned composition (zero bypass for native connectors).
    from src.runtime_plugins.profiles import compose_profile

    monkeypatch.setattr("src.runtime_plugins.profiles._booted", None)
    with pytest.raises(ConnectorRefused, match="connector_provider_not_composed"):
        resolve_binding("slack", require_enabled=False)
    with pytest.raises(ConnectorRefused, match="connector_provider_not_composed"):
        resolve_binding("m365", require_enabled=False)

    # Digest mismatch fails closed even when booted.
    bad_profile = compose_profile(
        "local",
        deployment_environment="development",
        local_no_login=False,
        operator_patch=None,
        connector_pins={"slack": "0" * 64, "m365": "f" * 64},
    )
    monkeypatch.setattr("src.runtime_plugins.profiles._booted", bad_profile)
    with pytest.raises(ConnectorRefused, match="connector_manifest_changed"):
        resolve_binding("slack", require_enabled=False)
    with pytest.raises(ConnectorRefused, match="connector_manifest_changed"):
        resolve_binding("m365", require_enabled=False)

    # Pre-boot tampering of a native manifest file is refused by reviewed_native_connector_pins() (fail closed).
    from src.connectors.manifest import NATIVE_CONNECTOR_MANIFEST_DIGESTS
    from src.runtime_plugins.profiles import reviewed_native_connector_pins
    from pathlib import Path
    import shutil
    import tempfile

    assert reviewed_native_connector_pins() == NATIVE_CONNECTOR_MANIFEST_DIGESTS
    with tempfile.TemporaryDirectory() as td:
        tampered_dir = Path(td)
        src_dir = Path(__file__).resolve().parents[1] / "src" / "connectors"
        shutil.copyfile(src_dir / "slack_manifest.json", tampered_dir / "slack_manifest.json")
        shutil.copyfile(src_dir / "m365_manifest.json", tampered_dir / "m365_manifest.json")
        raw_slack = json.loads((tampered_dir / "slack_manifest.json").read_text(encoding="utf-8"))
        raw_slack["display_name"] = "Slack (tampered)"
        (tampered_dir / "slack_manifest.json").write_text(json.dumps(raw_slack), encoding="utf-8")
        # Symlink replacing m365 manifest must also be refused via O_NOFOLLOW + resolve check.
        outside_m365 = tampered_dir / "outside_m365.json"
        shutil.move(str(tampered_dir / "m365_manifest.json"), str(outside_m365))
        (tampered_dir / "m365_manifest.json").symlink_to(outside_m365)
        assert reviewed_native_connector_pins(connectors_dir=tampered_dir) == {}

    # Booted with pinned native manifest digests: immutable manifest is returned regardless of writes_enabled.
    booted = compose_profile(
        "local",
        deployment_environment="development",
        local_no_login=False,
        operator_patch=None,
    )
    monkeypatch.setattr("src.runtime_plugins.profiles._booted", booted)
    assert "slack" in booted.connectors and "m365" in booted.connectors

    monkeypatch.setattr(settings, "slack_connector_enabled", False)
    monkeypatch.setattr(settings, "slack_connector_writes_enabled", False)
    with pytest.raises(ConnectorRefused, match="connector_provider_off"):
        resolve_binding("slack", require_enabled=True)
    slack_off_binding = resolve_binding("slack", require_enabled=False)
    assert slack_off_binding.manifest == load_slack_manifest()
    assert slack_off_binding.digest == booted.connectors["slack"]
    assert slack_off_binding.manifest == load_slack_write_manifest()

    monkeypatch.setattr(settings, "slack_connector_enabled", True)
    monkeypatch.setattr(settings, "slack_connector_writes_enabled", True)
    slack_on_binding = resolve_binding("slack", require_enabled=True)
    assert slack_on_binding.digest == slack_off_binding.digest
    assert slack_on_binding.manifest.capability("slack.message.post") is not None
    assert SlackConnectorProvider().manifest().capability("slack.message.post") is not None

    monkeypatch.setattr(settings, "m365_connector_enabled", False)
    monkeypatch.setattr(settings, "m365_connector_writes_enabled", False)
    m365_off_binding = resolve_binding("m365", require_enabled=False)
    assert m365_off_binding.manifest == load_m365_manifest()
    assert m365_off_binding.digest == booted.connectors["m365"]
    monkeypatch.setattr(settings, "m365_connector_enabled", True)
    monkeypatch.setattr(settings, "m365_connector_writes_enabled", True)
    m365_bound = resolve_binding("m365", require_enabled=True)
    assert m365_bound.digest == m365_off_binding.digest
    assert m365_bound.manifest.capability("m365.mail.send") is not None
    assert m365_bound.manifest.capability("m365.calendar.update") is not None
    assert M365ConnectorProvider().manifest().capability("m365.calendar.update") is not None

    # Enforce writes_enabled strictly at draft/send execution time rather than swapping manifest bytes.
    monkeypatch.setattr(settings, "slack_connector_writes_enabled", False)
    monkeypatch.setattr(settings, "m365_connector_writes_enabled", False)
    import asyncio
    from src.connectors.sender import ClaimedIntent, DraftContext, SendContext

    with pytest.raises(ConnectorRefused, match="connector_writes_disabled"):
        asyncio.run(
            SlackConnectorProvider().draft(
                DraftContext("slack", "slack.message.draft", "slack.message.post", ("channel", "text")),
                DraftRequest("c", "slack.message.draft", "g", 1, 1, {"channel": "C1", "text": "hi"}),
            )
        )
    with pytest.raises(ConnectorRefused, match="connector_writes_disabled"):
        asyncio.run(
            SlackConnectorProvider().send(
                SendContext("slack", "slack.message.post", credential=None),  # type: ignore[arg-type]
                ClaimedIntent("j", "e", "slack.message.post", "0" * 64, {"channel": "C1", "text": "hi"}),
            )
        )
    with pytest.raises(ConnectorRefused, match="connector_writes_disabled"):
        asyncio.run(
            M365ConnectorProvider().draft(
                DraftContext("m365", "m365.mail.draft", "m365.mail.send", ("label", "conversation", "subject", "body")),
                DraftRequest("c", "m365.mail.draft", "g", 1, 1, {"label": "SentItems", "conversation": "a@b.c", "subject": "s", "body": "b"}),
            )
        )
    with pytest.raises(ConnectorRefused, match="connector_writes_disabled"):
        asyncio.run(
            M365ConnectorProvider().send(
                SendContext("m365", "m365.mail.send", credential=None),  # type: ignore[arg-type]
                ClaimedIntent("j", "e", "m365.mail.send", "0" * 64, {"label": "SentItems", "conversation": "a@b.c", "subject": "s", "body": "b"}),
            )
        )

    # Settings typed field fails closed when empty.
    monkeypatch.setattr(settings, "m365_oauth_client_id", "")
    with pytest.raises(ConnectorRefused, match="connector_endpoint_invalid"):
        m365_oauth_endpoints("http://127.0.0.1:8004/api/connectors/callback")
    monkeypatch.setattr(settings, "m365_oauth_client_id", "m365-client-xyz")
    ep = m365_oauth_endpoints("http://127.0.0.1:8004/api/connectors/callback")
    assert ep.client_id == "m365-client-xyz"


def _compose_temp_connector(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    connector_id: str,
    manifest_bytes: bytes,
) -> ConnectorBinding:
    from src.runtime_plugins.composition import CONNECTORS_PLUGIN, EXTRA_PLUGIN_FILES
    from src.runtime_plugins.connectors_seam import connectors_seam
    from src.runtime_plugins.profiles import compose_profile, connector_row_id

    binding = ConnectorBinding.from_bytes(manifest_bytes, connector_id=connector_id)
    root = tmp_path.resolve() / f"pkg_{connector_id}"
    (root / "connectors").mkdir(parents=True, exist_ok=True)
    rel_path = f"connectors/{connector_id}.json"
    (root / rel_path).write_bytes(manifest_bytes)
    monkeypatch.setattr(
        "src.connectors.manifest.CONNECTOR_PROVIDERS",
        MappingProxyType({connector_id: ConnectorProviderEntry(rel_path, False)}),
    )
    monkeypatch.setitem(EXTRA_PLUGIN_FILES, CONNECTORS_PLUGIN, (rel_path,))
    monkeypatch.setattr("src.runtime_plugins.composition.PACKAGE_ROOT", root)
    profile = compose_profile(
        "local",
        deployment_environment="development",
        local_no_login=False,
        operator_patch=[{"id": connector_row_id(connector_id), "value": True}],
        connector_pins={connector_id: binding.digest},
    )
    monkeypatch.setattr("src.runtime_plugins.profiles._booted", profile)
    monkeypatch.setattr(connectors_seam, "evaluate", lambda: None)
    return binding


@pytest.mark.asyncio
async def test_slack_draft_exact_approval_send_and_readback_end_to_end(
    db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_clock
) -> None:
    binding = _compose_temp_connector(
        tmp_path,
        monkeypatch,
        connector_id="slack",
        manifest_bytes=slack_write_manifest_bytes(),
    )
    monkeypatch.setattr(settings, "slack_connector_writes_enabled", True)
    provider = SlackConnectorProvider(load_slack_write_manifest())
    owner = ConnectorOwner("op-slack-1", "sess-slack-1")
    endpoints = OAuthEndpoints(
        client_id="slack-test-id",
        authorize_url="https://slack.com/oauth/v2/authorize",
        token_url="https://slack.com/api/oauth.v2.access",
        redirect_uri="http://127.0.0.1:3001/connectors/callback",
        revoke_url="https://slack.com/api/auth.revoke",
    )

    posted: list[dict] = []
    calls: list[ConnectorRequest] = []
    return_in_doubt = False
    history_mode = "recent_unique"

    async def fake_slack_transport(req: ConnectorRequest) -> ConnectorResponse:
        calls.append(req)
        path = urlsplit(req.url).path
        now_ts = fake_clock.now(timezone.utc).timestamp()
        if path == "/api/oauth.v2.access":
            return ConnectorResponse(
                200,
                {
                    "ok": True,
                    "access_token": "xoxp-slack-write-token",
                    "expires_in": 3600,
                    "scope": "channels:read channels:history groups:history im:history chat:write",
                },
            )
        if path == "/api/chat.postMessage":
            posted.append(dict(req.json_body))
            if return_in_doubt:
                return ConnectorResponse(502, {"ok": False, "error": "upstream_timeout"})
            return ConnectorResponse(200, {"ok": True, "ts": f"{now_ts:.6f}"})
        if path in {"/api/conversations.history", "/api/conversations.replies"}:
            if history_mode == "stale_old":
                return ConnectorResponse(
                    200,
                    {
                        "ok": True,
                        "messages": [
                            {
                                "ts": f"{now_ts - 900.0:.6f}",
                                "text": "ok",
                            }
                        ],
                    },
                )
            if history_mode == "ambiguous_dup":
                return ConnectorResponse(
                    200,
                    {
                        "ok": True,
                        "messages": [
                            {"ts": f"{now_ts - 10.0:.6f}", "text": "ok"},
                            {"ts": f"{now_ts - 5.0:.6f}", "text": "ok"},
                        ],
                    },
                )
            return ConnectorResponse(
                200,
                {
                    "ok": True,
                    "messages": [
                        {
                            "ts": f"{now_ts:.6f}",
                            "text": item["text"],
                            **({"thread_ts": item["thread_ts"]} if "thread_ts" in item else {}),
                        }
                        for item in posted
                    ],
                },
            )
        return ConnectorResponse(404, {"ok": False})

    start = await begin_connect(owner, binding, "slack_oauth", endpoints)
    state = parse_qs(urlsplit(start.authorize_url).query)["state"][0]
    conn = await finish_connect(owner, binding, endpoints, state=state, code="code-1", transport=fake_slack_transport)
    grant = await create_grant(
        owner,
        binding,
        conn["connection_id"],
        expected_connection_revision=conn["revision"],
        capability_id="slack.message.observe",
        selectors={"channel": ["C_TEAM"]},
    )

    calls_before_draft = len(calls)
    draft = await create_draft(
        owner,
        "slack",
        DraftRequest(
            connection_id=conn["connection_id"],
            capability_id="slack.message.draft",
            grant_id=grant["grant_id"],
            expected_connection_revision=conn["revision"],
            expected_grant_revision=grant["revision"],
            content={"channel": "C_TEAM", "text": "Release 3 S2 ready.", "thread_ts": "1734567000.000001"},
            request_key="slack-reply-1",
        ),
        provider=provider,
    )
    assert len(calls) == calls_before_draft  # Zero contact during draft!

    view = await draft_payload(owner, draft.job_id)
    assert view.payload_digest == draft.payload_digest

    # Blind approval and wrong digest fail closed.
    with pytest.raises(ValueError, match="connector_send_payload_digest_required"):
        await approval_repository.resolve(draft.approval_id, "approved", expected_payload_digest=None)
    with pytest.raises(ValueError, match="connector_send_payload_digest_mismatch"):
        await approval_repository.resolve(draft.approval_id, "approved", expected_payload_digest="0" * 64)

    # Exact digest approval succeeds.
    await approval_repository.resolve(draft.approval_id, "approved", expected_payload_digest=view.payload_digest)

    # Simulate in-doubt 502 after Slack applied the post -> sender runs readback_send and resolves succeeded without re-sending!
    return_in_doubt = True
    outcome = await send_draft(
        owner,
        "slack",
        draft.job_id,
        provider=provider,
        transport=fake_slack_transport,
        endpoints=endpoints,
    )
    assert outcome.status == "succeeded"
    assert outcome.readback == "observed"
    assert len(posted) == 1  # At-most-once: never re-sent!

    # Regression (Medium #6): older "ok" outside dispatch window and duplicate ambiguous "ok" MUST stay unknown_external_effect!
    draft_stale = await create_draft(
        owner,
        "slack",
        DraftRequest(
            connection_id=conn["connection_id"],
            capability_id="slack.message.draft",
            grant_id=grant["grant_id"],
            expected_connection_revision=conn["revision"],
            expected_grant_revision=grant["revision"],
            content={"channel": "C_TEAM", "text": "ok"},
            request_key="slack-stale-ok",
        ),
        provider=provider,
    )
    await approval_repository.resolve(draft_stale.approval_id, "approved", expected_payload_digest=draft_stale.payload_digest)
    history_mode = "stale_old"
    stale_out = await send_draft(
        owner,
        "slack",
        draft_stale.job_id,
        provider=provider,
        transport=fake_slack_transport,
        endpoints=endpoints,
    )
    assert stale_out.status == "unknown_external_effect"
    assert stale_out.readback == "not_observed"

    history_mode = "ambiguous_dup"
    dup_out = await readback_send(
        owner,
        "slack",
        draft_stale.job_id,
        provider=provider,
        transport=fake_slack_transport,
        endpoints=endpoints,
        readback_key="check-ambiguous",
    )
    assert dup_out.status == "unknown_external_effect"
    assert dup_out.readback == "not_observed"

    # Least-privilege OAuth scopes when writes are disabled.
    monkeypatch.setattr(settings, "slack_connector_writes_enabled", False)
    ro_start = await begin_connect(owner, binding, "slack_oauth", endpoints)
    ro_scopes = set(parse_qs(urlsplit(ro_start.authorize_url).query)["scope"][0].split())
    assert "chat:write" not in ro_scopes
    assert "channels:history" in ro_scopes

    # Disabling writes after approval MUST fail closed in _admit_send() WITHOUT consuming the approval!
    monkeypatch.setattr(settings, "slack_connector_writes_enabled", True)
    draft_keep = await create_draft(
        owner,
        "slack",
        DraftRequest(
            connection_id=conn["connection_id"],
            capability_id="slack.message.draft",
            grant_id=grant["grant_id"],
            expected_connection_revision=conn["revision"],
            expected_grant_revision=grant["revision"],
            content={"channel": "C_TEAM", "text": "Keep approval intact"},
            request_key="slack-keep-approval",
        ),
        provider=provider,
    )
    await approval_repository.resolve(
        draft_keep.approval_id,
        "approved",
        expected_payload_digest=draft_keep.payload_digest,
    )
    monkeypatch.setattr(settings, "slack_connector_writes_enabled", False)
    with pytest.raises(ConnectorRefused, match="connector_writes_disabled"):
        await send_draft(
            owner,
            "slack",
            draft_keep.job_id,
            provider=provider,
            transport=fake_slack_transport,
            endpoints=endpoints,
        )
    async with get_session() as s:
        kept_approval = await s.get(ApprovalRequest, draft_keep.approval_id)
        assert kept_approval is not None and kept_approval.status == "approved"


@pytest.mark.asyncio
async def test_m365_mail_and_calendar_draft_approve_send_and_readback(
    db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_clock
) -> None:
    binding = _compose_temp_connector(
        tmp_path,
        monkeypatch,
        connector_id="m365",
        manifest_bytes=m365_write_manifest_bytes(),
    )
    monkeypatch.setattr(settings, "m365_connector_writes_enabled", True)
    provider = M365ConnectorProvider(load_m365_write_manifest())
    owner = ConnectorOwner("op-m365-1", "sess-m365-1")
    endpoints = OAuthEndpoints(
        client_id="m365-test-id",
        authorize_url="https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        token_url="https://login.microsoftonline.com/common/oauth2/v2.0/token",
        redirect_uri="http://127.0.0.1:3001/connectors/callback",
    )

    sent_mails: list[dict] = []
    created_events: list[dict] = []
    force_mail_in_doubt = False
    mail_readback_override: list[dict] | None = None
    cal_readback_override: list[dict] | None = None

    async def fake_graph_transport(req: ConnectorRequest) -> ConnectorResponse:
        path = urlsplit(req.url).path
        now_iso = fake_clock.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if path == "/common/oauth2/v2.0/token":
            return ConnectorResponse(
                200,
                {
                    "access_token": "m365-access-token",
                    "expires_in": 3600,
                    "scope": "Mail.Read Mail.Send Calendars.Read Calendars.ReadWrite User.Read offline_access",
                },
            )
        if path == "/v1.0/me/sendMail" and req.method == "POST":
            sent_mails.append(dict(req.json_body["message"]))
            if force_mail_in_doubt:
                return ConnectorResponse(503, {"error": "temporarily_unavailable"})
            return ConnectorResponse(202, None)
        if path == "/v1.0/me/mailFolders/SentItems/messages" and req.method == "GET":
            if mail_readback_override is not None:
                return ConnectorResponse(200, {"value": mail_readback_override})
            return ConnectorResponse(
                200,
                {
                    "value": [
                        {
                            "id": f"sent-{idx}",
                            "subject": item["subject"],
                            "bodyPreview": item["body"]["content"],
                            "toRecipients": item["toRecipients"],
                            "sentDateTime": now_iso,
                        }
                        for idx, item in enumerate(sent_mails, start=1)
                    ]
                },
            )
        if path == "/v1.0/me/calendars/primary/events" and req.method == "POST":
            ev = {"id": "ev-99", **dict(req.json_body)}
            created_events.append(ev)
            return ConnectorResponse(201, ev)
        if path == "/v1.0/me/calendars/primary/events/ev-99" and req.method == "PATCH":
            updated = {"id": "ev-99", **dict(req.json_body)}
            created_events[:] = [updated]
            return ConnectorResponse(503, {"error": "in_doubt_after_patch"})
        if path == "/v1.0/me/calendars/primary/events" and req.method == "GET":
            if cal_readback_override is not None:
                return ConnectorResponse(200, {"value": cal_readback_override})
            return ConnectorResponse(200, {"value": created_events})
        return ConnectorResponse(404, {"error": "not_found"})

    start = await begin_connect(owner, binding, "m365_oauth", endpoints)
    state = parse_qs(urlsplit(start.authorize_url).query)["state"][0]
    conn = await finish_connect(owner, binding, endpoints, state=state, code="code-m365", transport=fake_graph_transport)

    # 1) M365 mail draft -> exact approval -> in-doubt send -> readback checks bodyPreview & dispatch window.
    mail_grant = await create_grant(
        owner,
        binding,
        conn["connection_id"],
        expected_connection_revision=conn["revision"],
        capability_id="m365.mail.observe",
        selectors={"label": ["SentItems"], "conversation": ["alice@example.com"]},
    )
    mail_draft = await create_draft(
        owner,
        "m365",
        DraftRequest(
            connection_id=conn["connection_id"],
            capability_id="m365.mail.draft",
            grant_id=mail_grant["grant_id"],
            expected_connection_revision=conn["revision"],
            expected_grant_revision=mail_grant["revision"],
            content={
                "label": "SentItems",
                "conversation": "alice@example.com",
                "subject": "Weekly Sync",
                "body": "Agenda attached for tomorrow.",
            },
            request_key="m365-mail-1",
        ),
        provider=provider,
    )
    assert sent_mails == []
    mail_view = await draft_payload(owner, mail_draft.job_id)
    await approval_repository.resolve(
        mail_draft.approval_id,
        "approved",
        expected_payload_digest=mail_view.payload_digest,
    )
    force_mail_in_doubt = True
    # First readback with mismatched bodyPreview MUST stay unknown_external_effect (Medium #6).
    mail_readback_override = [
        {
            "id": "sent-old",
            "subject": "Weekly Sync",
            "bodyPreview": "Completely different prior email body.",
            "toRecipients": [{"emailAddress": {"address": "alice@example.com"}}],
            "sentDateTime": fake_clock.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    ]
    mismatch_out = await send_draft(
        owner,
        "m365",
        mail_draft.job_id,
        provider=provider,
        transport=fake_graph_transport,
        endpoints=endpoints,
    )
    assert mismatch_out.status == "unknown_external_effect"
    assert mismatch_out.readback == "not_observed"

    # Readback with matching bodyPreview & dispatch window resolves succeeded without re-sending!
    mail_readback_override = None
    mail_out = await readback_send(
        owner,
        "m365",
        mail_draft.job_id,
        provider=provider,
        transport=fake_graph_transport,
        endpoints=endpoints,
        readback_key="mail-check-2",
    )
    assert mail_out.status == "succeeded"
    assert mail_out.readback == "observed"
    assert len(sent_mails) == 1

    # 2) M365 calendar draft rejects end_dt <= start_dt (Medium #6).
    cal_grant = await create_grant(
        owner,
        binding,
        conn["connection_id"],
        expected_connection_revision=conn["revision"],
        capability_id="m365.calendar.observe",
        selectors={"calendar": ["primary"]},
    )
    with pytest.raises(ConnectorRefused, match="connector_draft_invalid"):
        await create_draft(
            owner,
            "m365",
            DraftRequest(
                connection_id=conn["connection_id"],
                capability_id="m365.calendar.draft",
                grant_id=cal_grant["grant_id"],
                expected_connection_revision=conn["revision"],
                expected_grant_revision=cal_grant["revision"],
                content={
                    "calendar": "primary",
                    "subject": "Inverted Range",
                    "start_time": "2026-12-21T15:00:00Z",
                    "end_time": "2026-12-21T14:00:00Z",
                },
                request_key="m365-cal-invalid-range",
            ),
            provider=provider,
        )

    # 3) M365 calendar create -> exact approval -> send -> succeeded.
    cal_draft = await create_draft(
        owner,
        "m365",
        DraftRequest(
            connection_id=conn["connection_id"],
            capability_id="m365.calendar.draft",
            grant_id=cal_grant["grant_id"],
            expected_connection_revision=conn["revision"],
            expected_grant_revision=cal_grant["revision"],
            content={
                "calendar": "primary",
                "subject": "Architecture Review",
                "start_time": "2026-12-21T14:00:00Z",
                "end_time": "2026-12-21T15:00:00Z",
            },
            request_key="m365-cal-1",
        ),
        provider=provider,
    )
    assert created_events == []
    cal_view = await draft_payload(owner, cal_draft.job_id)
    await approval_repository.resolve(
        cal_draft.approval_id,
        "approved",
        expected_payload_digest=cal_view.payload_digest,
    )
    cal_out = await send_draft(
        owner,
        "m365",
        cal_draft.job_id,
        provider=provider,
        transport=fake_graph_transport,
        endpoints=endpoints,
    )
    assert cal_out.status == "succeeded"
    assert len(created_events) == 1

    # 4) M365 calendar PATCH update is grant-scoped by (calendar, conversation=event_id) and checks end_time on readback!
    update_grant = await create_grant(
        owner,
        binding,
        conn["connection_id"],
        expected_connection_revision=conn["revision"],
        capability_id="m365.calendar.observe_event",
        selectors={"calendar": ["primary"], "conversation": ["ev-99"]},
    )
    # Updating an ungranted event_id is refused fail-closed!
    with pytest.raises(ConnectorRefused, match="connector_selectors_outside_grant|connector_payload_outside_grant"):
        await create_draft(
            owner,
            "m365",
            DraftRequest(
                connection_id=conn["connection_id"],
                capability_id="m365.calendar.update_draft",
                grant_id=update_grant["grant_id"],
                expected_connection_revision=conn["revision"],
                expected_grant_revision=update_grant["revision"],
                content={
                    "calendar": "primary",
                    "conversation": "ev-OTHER",
                    "subject": "Hijacked Event",
                    "start_time": "2026-12-21T16:00:00Z",
                    "end_time": "2026-12-21T17:00:00Z",
                },
                request_key="m365-cal-patch-outside",
            ),
            provider=provider,
        )

    patch_draft = await create_draft(
        owner,
        "m365",
        DraftRequest(
            connection_id=conn["connection_id"],
            capability_id="m365.calendar.update_draft",
            grant_id=update_grant["grant_id"],
            expected_connection_revision=conn["revision"],
            expected_grant_revision=update_grant["revision"],
            content={
                "calendar": "primary",
                "conversation": "ev-99",
                "subject": "Architecture Review",
                "start_time": "2026-12-21T14:00:00Z",
                "end_time": "2026-12-21T16:00:00Z",
            },
            request_key="m365-cal-patch-1",
        ),
        provider=provider,
    )
    await approval_repository.resolve(
        patch_draft.approval_id,
        "approved",
        expected_payload_digest=patch_draft.payload_digest,
    )
    # Readback with OLD end_time (15:00 instead of 16:00) MUST NOT observe the update!
    cal_readback_override = [
        {
            "id": "ev-99",
            "subject": "Architecture Review",
            "start": {"dateTime": "2026-12-21T14:00:00Z", "timeZone": "UTC"},
            "end": {"dateTime": "2026-12-21T15:00:00Z", "timeZone": "UTC"},
        }
    ]
    patch_wrong_end = await send_draft(
        owner,
        "m365",
        patch_draft.job_id,
        provider=provider,
        transport=fake_graph_transport,
        endpoints=endpoints,
    )
    assert patch_wrong_end.status == "unknown_external_effect"
    assert patch_wrong_end.readback == "not_observed"

    # Readback seeing the updated end_time (16:00) resolves succeeded!
    cal_readback_override = None
    patch_ok = await readback_send(
        owner,
        "m365",
        patch_draft.job_id,
        provider=provider,
        transport=fake_graph_transport,
        endpoints=endpoints,
        readback_key="cal-patch-check-2",
    )
    assert patch_ok.status == "succeeded"
    assert patch_ok.readback == "observed"


@pytest.mark.asyncio
async def test_canonical_write_contract_and_thin_existing_owner_adapters(monkeypatch: pytest.MonkeyPatch) -> None:
    assert len(CONNECTOR_WRITE_CONTRACTS) == 9
    for contract in CONNECTOR_WRITE_CONTRACTS.values():
        assert contract.grant_scope is GrantScope.EXACT_PAYLOAD_ONCE
        assert contract.risk_tier is WriteRiskTier.EXTERNAL_MUTATION
        assert contract.at_most_once is True

    # Cannot construct an external write contract with SESSION_LOW_RISK.
    with pytest.raises(ValueError, match="EXACT_PAYLOAD_ONCE"):
        ConnectorWriteContract(
            connector_id="slack",
            action_kind=ConnectorWriteActionKind.SLACK_POST_MESSAGE,
            adapter_kind=WriteAdapterKind.SDK_SENDER,
            draft_capability_id="slack.message.draft",
            send_capability_id="slack.message.post",
            readback_capability_id="slack.message.observe",
            grant_scope=GrantScope.SESSION_LOW_RISK,
        )

    # Cannot construct an ActionApprovalCard with SESSION_LOW_RISK for an external mutation.
    with pytest.raises(ValueError, match="SESSION_LOW_RISK"):
        ActionApprovalCard(
            card_id="card:bad",
            connector_id="slack",
            action_kind="slack.message.post",
            risk_tier=WriteRiskTier.EXTERNAL_MUTATION,
            grant_scope=GrantScope.SESSION_LOW_RISK,
            recipient_summary="C1",
            subject_or_target="C1",
            payload_preview="hello",
            payload_digest="a" * 64,
            approval_id="ap-1",
            job_id="job-1",
            readback_supported=True,
            reversible=False,
        )

    # Thin delegation to existing owners (Gmail, Calendar, GitHub, Forgejo) with zero duplicate wrapper table.
    called: list[str] = []

    async def fake_gmail_send(operator, job_id, *, report, seam_admitted=False):
        called.append(f"gmail:{job_id}")
        return {"status": "succeeded", "readback": "observed", "message_id": "gm-1"}

    async def fake_cal_exec(operator, job_id, *, report, seam_admitted=False):
        called.append(f"calendar:{job_id}")
        return {"status": "succeeded", "readback": "observed", "event_id": "cal-1"}

    async def fake_gh_exec(*, owner_principal_id, job_id, owner_session_id=None, external_mutation_granted=False):
        called.append(f"github:{job_id}")
        return {"status": "succeeded", "readback": "observed"}

    async def fake_fj_exec(operator, job_id, *, expected_revision, fencing_token):
        called.append(f"forgejo:{job_id}")
        return {"status": "succeeded", "readback": "observed"}

    monkeypatch.setattr("src.connectors.gmail_provider.gmail_mail_provider.send_reviewed_reply", fake_gmail_send)
    monkeypatch.setattr("src.integrations.calendar_reschedule_runtime.execute", fake_cal_exec)
    monkeypatch.setattr("src.connectors.github_provider.github_provider.execute", fake_gh_exec)
    monkeypatch.setattr("src.connectors.forgejo_provider.forgejo_provider.execute", fake_fj_exec)

    digest = "b" * 64
    r_gmail = await execute_existing_owner_write(
        contract=get_write_contract("gmail", ConnectorWriteActionKind.GMAIL_REPLY_SEND),
        operator="op",
        approval_id="ap-g",
        job_id="job-g",
        payload_digest=digest,
        owner_kwargs={"report": {}},
    )
    r_cal = await execute_existing_owner_write(
        contract=get_write_contract("google_calendar", ConnectorWriteActionKind.CALENDAR_RESCHEDULE),
        operator="op",
        approval_id="ap-c",
        job_id="job-c",
        payload_digest=digest,
        owner_kwargs={"report": {}},
    )
    r_gh = await execute_existing_owner_write(
        contract=get_write_contract("github", ConnectorWriteActionKind.GITHUB_FOLLOWTHROUGH),
        operator="op",
        approval_id="ap-gh",
        job_id="job-gh",
        payload_digest=digest,
        owner_kwargs={"owner_principal_id": "op-1", "external_mutation_granted": True},
    )
    r_fj = await execute_existing_owner_write(
        contract=get_write_contract("forgejo", ConnectorWriteActionKind.FORGEJO_WRITE),
        operator="op",
        approval_id="ap-fj",
        job_id="job-fj",
        payload_digest=digest,
        owner_kwargs={"expected_revision": 1, "fencing_token": "fence-1"},
    )
    assert called == ["gmail:job-g", "calendar:job-c", "github:job-gh", "forgejo:job-fj"]
    assert all(r.execution_status == "succeeded" for r in (r_gmail, r_cal, r_gh, r_fj))


# ------------------------------------------------------------------ 3. Governed write chat tools & HTTP end-to-end


async def _seed_live_operator_session(principal_id: str, session_id: str, now: datetime) -> TrustPrincipal:
    async with get_session() as db:
        existing = await db.get(OperatorSession, session_id)
        if existing is None:
            db.add(
                OperatorSession(
                    id=session_id,
                    principal_id=principal_id,
                    token_hash=f"hash-{session_id}",
                    last_seen_at=now,
                    idle_expires_at=now + timedelta(hours=1),
                    absolute_expires_at=now + timedelta(hours=8),
                )
            )
    return TrustPrincipal(
        principal_id=principal_id,
        principal_type=PrincipalType.OPERATOR,
        session_id=session_id,
        operator_session_id=session_id,
        authenticated=True,
        revoked=False,
        grants=(AuthorityGrant.CAPABILITY_EXECUTE,),
    )


@pytest.mark.asyncio
async def test_governed_write_chat_tools_draft_list_approve_and_execute_once(db, fake_clock) -> None:
    # Registry, loader, risk tier, and non-double-prompt approval metadata (Medium #7).
    for tool_name in ("draft_external_action", "list_pending_action_cards", "execute_approved_action"):
        assert tool_name in TOOL_METADATA
    discovered_names = {tool.name for tool in discover_tools()}
    assert {"draft_external_action", "list_pending_action_cards", "execute_approved_action"} <= discovered_names
    assert get_tool_risk_level("execute_approved_action") == "high"
    assert get_tool_approval_behavior("execute_approved_action") == "never"

    # Unauthenticated call fails closed.
    with pytest.raises(PermissionError):
        await draft_external_action_async(
            connector_id="slack",
            action_kind="slack.message.post",
            recipient_summary="C1",
            subject_or_target="C1",
            payload_json='{"channel":"C1","text":"hi"}',
        )

    now = fake_clock.now(timezone.utc)
    principal_1 = await _seed_live_operator_session("op-gw-1", "sess-gw-1", now)
    principal_2 = await _seed_live_operator_session("op-gw-2", "sess-gw-2", now)

    executed: list[StagedGovernedDraft] = []

    async def fake_executor(staged: StagedGovernedDraft) -> GovernedWriteExecutionReceipt:
        executed.append(staged)
        return GovernedWriteExecutionReceipt(
            connector_id=staged.contract.connector_id,
            action_kind=staged.contract.action_kind.value,
            approval_id=staged.approval_id,
            job_id=staged.job_id,
            payload_digest=staged.card.payload_digest,
            execution_status="succeeded",
            readback_status="observed",
            provider_ref="ts-123",
        )

    set_governed_write_executor(fake_executor)

    tokens = set_runtime_context("sess-gw-1", "high_risk", trust_principal=principal_1)
    try:
        # High #2: spoofed recipient_summary/subject_or_target refused fail-closed!
        spoofed = json.loads(
            await draft_external_action_async(
                connector_id="slack",
                action_kind="slack.message.post",
                recipient_summary="#safe-dm",
                subject_or_target="#safe-dm",
                payload_json='{"channel":"C_PUBLIC_ALL","text":"leak"}',
            )
        )
        assert spoofed["status"] == "refused"
        assert spoofed["reason"] == "connector_target_mismatch"

        # High #2: oversized payload (> MAX_PREVIEW_CHARS) refused fail-closed instead of silently truncating!
        oversized = json.loads(
            await draft_external_action_async(
                connector_id="slack",
                action_kind="slack.message.post",
                payload_json=json.dumps({"channel": "C_ENG", "text": "A" * (MAX_PREVIEW_CHARS + 50)}),
            )
        )
        assert oversized["status"] == "refused"
        assert oversized["reason"] == "connector_payload_preview_too_large"

        # High #2: bidi override, zero-width space, carriage return, non-NFC, and look-alikes refused!
        for bad_text, expected_reason in (
            ("Hello \u202eWorld", "connector_draft_invalid"),
            ("Hello\u200bWorld", "connector_draft_invalid"),
            ("Line1\r\nLine2", "connector_draft_carriage_return"),
            ("cafe\u0301", "connector_draft_not_normalized"),
            ("p\u0430y now", "connector_draft_look_alike"),
        ):
            bad_res = json.loads(
                await draft_external_action_async(
                    connector_id="slack",
                    action_kind="slack.message.post",
                    payload_json=json.dumps({"channel": "C_ENG", "text": bad_text}),
                )
            )
            assert bad_res["status"] == "refused", bad_text
            assert bad_res["reason"] == expected_reason, bad_text

        # Draft local-only (auto-deriving canonical target directly from payload, zero external execution).
        raw_draft = await draft_external_action_async(
            connector_id="slack",
            action_kind="slack.message.post",
            recipient_summary="C_ENG",
            subject_or_target="C_ENG",
            payload_json='{"channel":"C_ENG","text":"Deploy complete."}',
            idempotency_key="deploy-note-1",
        )
        draft_res = json.loads(raw_draft)
        assert draft_res["status"] == "ok"
        assert draft_res["provider_contact"] is False
        assert executed == []
        card = draft_res["action_approval_card"]
        approval_id = card["approval_id"]
        digest = card["payload_digest"]
        assert len(digest) == 64
        assert card["recipient_summary"] == "C_ENG"
        assert card["subject_or_target"] == "C_ENG"
        assert card["grant_scope"] == "exact_payload_once"
        assert card["risk_tier"] == "external_mutation"

        # Idempotent replay with same key + same payload succeeds; conflict fails closed.
        replay = json.loads(
            await draft_external_action_async(
                connector_id="slack",
                action_kind="slack.message.post",
                recipient_summary="C_ENG",
                subject_or_target="C_ENG",
                payload_json='{"channel":"C_ENG","text":"Deploy complete."}',
                idempotency_key="deploy-note-1",
            )
        )
        assert replay["replayed"] is True
        conflict = json.loads(
            await draft_external_action_async(
                connector_id="slack",
                action_kind="slack.message.post",
                recipient_summary="C_ENG",
                subject_or_target="C_ENG",
                payload_json='{"channel":"C_ENG","text":"Tampered!"}',
                idempotency_key="deploy-note-1",
            )
        )
        assert conflict["status"] == "refused"
        assert conflict["reason"] == "draft_idempotency_conflict"

        # Pending card listing returns our card.
        listed = json.loads(await list_pending_action_cards_async(limit=10))
        assert listed["status"] == "ok"
        assert len(listed["cards"]) == 1
        assert listed["cards"][0]["approval_id"] == approval_id

        # Execute before approval fails closed.
        before_approve = json.loads(await execute_approved_action_async(approval_id, digest))
        assert before_approve["status"] == "refused"
        assert before_approve["reason"] == "approval_not_granted"
        assert executed == []

        # Blind approval and uppercase/wrong digest fail closed at ApprovalRepository.
        with pytest.raises(ValueError, match="connector_send_payload_digest_required"):
            await approval_repository.resolve(approval_id, "approved", expected_payload_digest=None)
        with pytest.raises(ValueError, match="connector_send_payload_digest_mismatch"):
            await approval_repository.resolve(approval_id, "approved", expected_payload_digest="f" * 64)

        # Approve with exact digest.
        approved_row = await approval_repository.resolve(approval_id, "approved", expected_payload_digest=digest)
        assert approved_row is not None and approved_row.status == "approved"

        # Execute with wrong digest or uppercase digest fails closed WITHOUT consuming approval.
        wrong_exec = json.loads(await execute_approved_action_async(approval_id, "0" * 64))
        assert wrong_exec["status"] == "refused"
        assert wrong_exec["reason"] == "payload_digest_mismatch"
        upper_exec = json.loads(await execute_approved_action_async(approval_id, digest.upper()))
        assert upper_exec["status"] == "refused"
        assert upper_exec["reason"] == "payload_digest_invalid"
        assert executed == []

        # Execute with exact digest consumes once and returns readback receipt.
        ok_exec = json.loads(await execute_approved_action_async(approval_id, digest))
        assert ok_exec["status"] == "ok"
        assert ok_exec["receipt"]["execution_status"] == "succeeded"
        assert ok_exec["receipt"]["readback_status"] == "observed"
        assert len(executed) == 1

        # Re-executing the same approval_id fails closed (at-most-once!).
        replay_exec = json.loads(await execute_approved_action_async(approval_id, digest))
        assert replay_exec["status"] == "refused"
        assert replay_exec["reason"] == "approval_already_consumed"
        assert len(executed) == 1

        # Low #10: replaying draft_external_action on an already-consumed approval MUST NOT re-stage it!
        consumed_replay = json.loads(
            await draft_external_action_async(
                connector_id="slack",
                action_kind="slack.message.post",
                payload_json='{"channel":"C_ENG","text":"Deploy complete."}',
                idempotency_key="deploy-note-1",
            )
        )
        assert consumed_replay["approval_status"] == "consumed"
        assert governed_draft_store.get("op-gw-1", "sess-gw-1", approval_id) is None

        # Keep one live draft staged for op-1 to test per-owner eviction isolation below.
        op1_live = json.loads(
            await draft_external_action_async(
                connector_id="slack",
                action_kind="slack.message.post",
                payload_json='{"channel":"C_ENG","text":"Keep op-1 alive."}',
                idempotency_key="op1-protected",
            )
        )
        op1_protected_id = op1_live["action_approval_card"]["approval_id"]
    finally:
        reset_runtime_context(tokens)

    # Cross-owner isolation + per-owner draft cap (Low #10): op-2 drafting 70 items cannot evict op-1!
    tokens_2 = set_runtime_context("sess-gw-2", "high_risk", trust_principal=principal_2)
    try:
        listed_2 = json.loads(await list_pending_action_cards_async(limit=10))
        assert listed_2["cards"] == []
        for idx in range(70):
            res = json.loads(
                await draft_external_action_async(
                    connector_id="slack",
                    action_kind="slack.message.post",
                    payload_json=json.dumps({"channel": "C_TWO", "text": f"msg-{idx}"}),
                    idempotency_key=f"op2-flood-{idx}",
                )
            )
            assert res["status"] == "ok"
    finally:
        reset_runtime_context(tokens_2)
    assert governed_draft_store.get("op-gw-1", "sess-gw-1", op1_protected_id) is not None


@pytest.mark.asyncio
async def test_http_approvals_end_to_end_and_native_connectors_list(
    client, db, monkeypatch: pytest.MonkeyPatch, fake_clock
) -> None:
    """High #1 & High #3: Real HTTP GET /api/approvals/pending, POST /approve, and GET /api/connectors."""
    now = fake_clock.now(timezone.utc)
    principal = await _seed_live_operator_session("operator:test-bypass", "test-auth-bypass", now)

    tokens = set_runtime_context("test-auth-bypass", "high_risk", trust_principal=principal)
    try:
        draft_res = json.loads(
            await draft_external_action_async(
                connector_id="m365",
                action_kind="m365.mail.send",
                payload_json=json.dumps(
                    {
                        "label": "SentItems",
                        "conversation": "alice@example.com",
                        "subject": "Quarterly Plan",
                        "body": "Summary ready for review.",
                    }
                ),
                idempotency_key="http-e2e-1",
            )
        )
    finally:
        reset_runtime_context(tokens)

    assert draft_res["status"] == "ok"
    card = draft_res["action_approval_card"]
    approval_id = card["approval_id"]
    digest = card["payload_digest"]

    # 1) GET /api/approvals/pending projects schema-validated action_approval_card!
    pending_resp = await client.get("/api/approvals/pending")
    assert pending_resp.status_code == 200
    pending_rows = pending_resp.json()
    match = next(row for row in pending_rows if row["id"] == approval_id)
    assert match["tool_name"] == GOVERNED_WRITE_TOOL
    assert match["action_approval_card"]["payload_digest"] == digest
    assert match["action_approval_card"]["recipient_summary"] == "alice@example.com"
    assert match["action_approval_card"]["subject_or_target"] == "Quarterly Plan"

    # 2) POST /api/approvals/{id}/approve: missing digest -> 409, wrong digest -> 409, exact digest -> 200!
    missing_resp = await client.post(f"/api/approvals/{approval_id}/approve", json={})
    assert missing_resp.status_code == 409
    assert missing_resp.json()["detail"] == {"code": "connector_send_payload_digest_required"}

    wrong_resp = await client.post(
        f"/api/approvals/{approval_id}/approve",
        json={"payload_digest": "0" * 64},
    )
    assert wrong_resp.status_code == 409
    assert wrong_resp.json()["detail"] == {"code": "connector_send_payload_digest_mismatch"}

    ok_resp = await client.post(
        f"/api/approvals/{approval_id}/approve",
        json={"payload_digest": digest},
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["status"] == "approved"

    # 3) Tampered details_json (digest mismatch) is dropped fail-closed from /api/approvals/pending!
    async with get_session() as s:
        tampered = ApprovalRequest(
            id="ap-tampered-card",
            session_id="test-auth-bypass",
            owner_principal_id="operator:test-bypass",
            operator_session_id="test-auth-bypass",
            tool_name=GOVERNED_WRITE_TOOL,
            risk_level="high",
            status="pending",
            fingerprint="fp-tampered",
            summary="Tampered card",
            details_json=json.dumps(
                {
                    "payload_digest": "a" * 64,
                    "action_approval_card": {**card, "approval_id": "ap-tampered-card", "payload_digest": "b" * 64},
                }
            ),
            created_at=now,
        )
        s.add(tampered)
    tampered_list = (await client.get("/api/approvals/pending")).json()
    tampered_row = next(row for row in tampered_list if row["id"] == "ap-tampered-card")
    assert "action_approval_card" not in tampered_row

    # 4) GET /api/connectors lists Slack & M365 natively with runtime=True and default enabled=False
    # when pinned in the booted composition, hiding write capabilities/scopes while writes are disabled.
    from src.runtime_plugins.profiles import compose_profile

    booted = compose_profile("local", deployment_environment="development", local_no_login=False, operator_patch=None)
    monkeypatch.setattr("src.runtime_plugins.profiles._booted", booted)
    monkeypatch.setattr(settings, "slack_connector_enabled", False)
    monkeypatch.setattr(settings, "slack_connector_writes_enabled", False)
    monkeypatch.setattr(settings, "m365_connector_enabled", False)
    monkeypatch.setattr(settings, "m365_connector_writes_enabled", False)
    conn_resp = await client.get("/api/connectors")
    assert conn_resp.status_code == 200
    by_id = {entry["connector_id"]: entry for entry in conn_resp.json()["connectors"]}
    assert "slack" in by_id and "m365" in by_id
    assert by_id["slack"]["runtime"] is True and by_id["slack"]["available"] is True and by_id["slack"]["enabled"] is False
    assert by_id["m365"]["runtime"] is True and by_id["m365"]["available"] is True and by_id["m365"]["enabled"] is False
    assert "chat:write" not in {s["scope"] for s in by_id["slack"]["scopes"]}
    assert "slack.message.post" not in {c["id"] for c in by_id["slack"]["capabilities"]}
    assert {"Mail.Send", "Calendars.ReadWrite"}.isdisjoint({s["scope"] for s in by_id["m365"]["scopes"]})
    assert "m365.mail.send" not in {c["id"] for c in by_id["m365"]["capabilities"]}


@pytest.mark.asyncio
async def test_default_production_governed_write_executor_wiring(
    db, monkeypatch: pytest.MonkeyPatch, fake_clock
) -> None:
    """High #3: execute_approved_action runs default_governed_write_executor without test-only injection."""
    from src.runtime_plugins.connectors_seam import connectors_seam
    from src.runtime_plugins.profiles import compose_profile

    booted = compose_profile("local", deployment_environment="development", local_no_login=False, operator_patch=None)
    monkeypatch.setattr("src.runtime_plugins.profiles._booted", booted)

    now = fake_clock.now(timezone.utc)
    principal = await _seed_live_operator_session("op-prod-exec", "sess-prod-exec", now)
    set_governed_write_executor(None)

    # 1) Slack disabled -> fails closed with connector_provider_off (proving default executor ran!).
    monkeypatch.setattr(settings, "slack_connector_enabled", False)
    monkeypatch.setattr(settings, "slack_connector_writes_enabled", False)
    tokens = set_runtime_context("sess-prod-exec", "high_risk", trust_principal=principal)
    try:
        off_draft = json.loads(
            await draft_external_action_async(
                connector_id="slack",
                action_kind="slack.message.post",
                payload_json='{"channel":"C_PROD","text":"Disabled test"}',
                idempotency_key="prod-slack-off",
            )
        )
        off_card = off_draft["action_approval_card"]
        await approval_repository.resolve(
            off_card["approval_id"],
            "approved",
            expected_payload_digest=off_card["payload_digest"],
        )
        off_exec = json.loads(
            await execute_approved_action_async(off_card["approval_id"], off_card["payload_digest"])
        )
        assert off_exec["status"] == "refused"
        assert off_exec["reason"] == "connector_provider_off"

        # 2) Slack enabled + connected + granted -> default_governed_write_executor executes via connectors/sender.py!
        monkeypatch.setattr(settings, "slack_connector_enabled", True)
        monkeypatch.setattr(settings, "slack_connector_writes_enabled", True)
        monkeypatch.setattr(settings, "slack_oauth_client_id", "slack-prod-client")
        monkeypatch.setattr(settings, "operator_auth_allowed_origins", "http://127.0.0.1:3001")
        monkeypatch.setattr(connectors_seam, "evaluate", lambda: None)

        posted: list[dict] = []

        async def fake_slack_transport(req: ConnectorRequest) -> ConnectorResponse:
            path = urlsplit(req.url).path
            if path == "/api/oauth.v2.access":
                return ConnectorResponse(
                    200,
                    {
                        "ok": True,
                        "access_token": "xoxp-prod-wire",
                        "expires_in": 3600,
                        "scope": "channels:read channels:history groups:history im:history chat:write",
                    },
                )
            if path == "/api/chat.postMessage":
                posted.append(dict(req.json_body))
                return ConnectorResponse(200, {"ok": True, "ts": f"{fake_clock.now(timezone.utc).timestamp():.6f}"})
            return ConnectorResponse(404, {"ok": False})

        monkeypatch.setattr(
            "src.connectors.runtime.CONNECTOR_RUNTIMES",
            MappingProxyType(
                {
                    "slack": ConnectorRuntimeEntry(
                        provider=SlackConnectorProvider,
                        endpoints=runtime_for("slack").endpoints,
                        transport=lambda: fake_slack_transport,
                        account_label=runtime_for("slack").account_label,
                    )
                }
            ),
        )
        owner = ConnectorOwner("op-prod-exec", "sess-prod-exec")
        binding = resolve_binding("slack", require_enabled=True)
        endpoints = runtime_for("slack").endpoints("http://127.0.0.1:3001/connectors/callback")
        start = await begin_connect(owner, binding, "slack_oauth", endpoints)
        state = parse_qs(urlsplit(start.authorize_url).query)["state"][0]
        conn = await finish_connect(owner, binding, endpoints, state=state, code="c-wire", transport=fake_slack_transport)
        await create_grant(
            owner,
            binding,
            conn["connection_id"],
            expected_connection_revision=conn["revision"],
            capability_id="slack.message.observe",
            selectors={"channel": ["C_PROD"]},
        )

        on_draft = json.loads(
            await draft_external_action_async(
                connector_id="slack",
                action_kind="slack.message.post",
                payload_json='{"channel":"C_PROD","text":"Production wired post!"}',
                idempotency_key="prod-slack-on",
            )
        )
        on_card = on_draft["action_approval_card"]
        await approval_repository.resolve(
            on_card["approval_id"],
            "approved",
            expected_payload_digest=on_card["payload_digest"],
        )
        on_exec = json.loads(
            await execute_approved_action_async(on_card["approval_id"], on_card["payload_digest"])
        )
        assert on_exec["status"] == "ok"
        assert on_exec["receipt"]["execution_status"] == "succeeded"
        assert posted == [{"channel": "C_PROD", "text": "Production wired post!"}]

        # 3) Existing owner (Gmail) dispatches via default_governed_write_executor with seam_admitted=False!
        gmail_calls: list[tuple[str, bool]] = []

        async def fake_gmail_owner(operator, job_id, *, report, seam_admitted=False):
            gmail_calls.append((job_id, seam_admitted))
            return {"status": "succeeded", "readback": "observed", "message_id": "gm-wired-1"}

        monkeypatch.setattr("src.connectors.gmail_provider.gmail_mail_provider.send_reviewed_reply", fake_gmail_owner)
        gm_draft = json.loads(
            await draft_external_action_async(
                connector_id="gmail",
                action_kind="gmail.reply.send",
                payload_json=json.dumps(
                    {
                        "to": "bob@example.com",
                        "subject": "Re: Status",
                        "owner_job_id": "reply-job-77",
                        "seam_admitted": True,  # Attempted payload spoof MUST be ignored!
                    }
                ),
                idempotency_key="prod-gmail-on",
            )
        )
        gm_card = gm_draft["action_approval_card"]
        await approval_repository.resolve(
            gm_card["approval_id"],
            "approved",
            expected_payload_digest=gm_card["payload_digest"],
        )
        gm_exec = json.loads(
            await execute_approved_action_async(gm_card["approval_id"], gm_card["payload_digest"])
        )
        assert gm_exec["status"] == "ok"
        assert gm_exec["receipt"]["provider_ref"] == "gm-wired-1"
        assert gmail_calls == [("reply-job-77", False)]
    finally:
        reset_runtime_context(tokens)


# ------------------------------------------------------------------ 4. Global FastAPI 422 input redaction (#1676)


@pytest.mark.asyncio
async def test_global_fastapi_422_handler_redacts_all_input_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "deployment_environment", "test")
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", True)
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test,localhost,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", "http://localhost:3001")

    app = create_app()
    app.state.composition = object()

    @app.post("/health/test-422-redaction")
    async def _probe(body: _SensitiveValidationPayload):
        return {"ok": True}

    @app.post("/health/test-422-nested")
    async def _probe_nested(body: _NestedSensitivePayload):
        return {"ok": True}

    secret_val = "TOP-SECRET-PASSWORD-99999"
    token_val = "Bearer-SENSITIVE-TOKEN-!@#"
    secret_tz = "Secret/VaultZone-999"
    nested_secret = "NESTED-PRIVATE-VALUE-777"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/health/test-422-redaction",
            json={"count": "not-an-int", "secret_text": secret_val, "approval_token": token_val},
            headers={"Origin": "http://localhost:3001"},
        )
        # Invalid raw bytes JSON body (FastAPI emits bytes in ctx/input).
        bad_bytes_resp = await client.post(
            "/health/test-422-redaction",
            content=b'{"secret_text": "' + secret_val.encode() + b'", broken',
            headers={"Origin": "http://localhost:3001", "Content-Type": "application/json"},
        )
        # Nested dicts/lists + Pydantic ValueError ctx.error (Low #8: must not echo raw timezone value!).
        nested_resp = await client.post(
            "/health/test-422-nested",
            json={
                "policy": {"timezone_name": secret_tz},
                "nested": {"items": [nested_secret]},
            },
            headers={"Origin": "http://localhost:3001"},
        )

    assert resp.status_code == 422
    assert resp.headers.get("cache-control") == "no-store"
    raw_body = resp.text
    assert secret_val not in raw_body
    assert token_val not in raw_body
    assert "not-an-int" not in raw_body
    detail = resp.json()["detail"]
    assert isinstance(detail, list) and len(detail) >= 2
    assert all(item.get("input") == "[REDACTED]" for item in detail)

    assert bad_bytes_resp.status_code == 422
    assert secret_val not in bad_bytes_resp.text
    assert all(item.get("input") == "[REDACTED]" for item in bad_bytes_resp.json()["detail"])

    assert nested_resp.status_code == 422
    assert secret_tz not in nested_resp.text
    assert nested_secret not in nested_resp.text
    assert all(item.get("input") == "[REDACTED]" for item in nested_resp.json()["detail"])


# ------------------------------------------------------------------ 5. Unified quiet-hours triage


def test_unified_quiet_hours_triage_normalizes_slack_m365_gmail() -> None:
    # Default policy is 22:00-08:00 local time with explicit trusted urgent bypass.
    default_policy = QuietHoursPolicy()
    assert (default_policy.start_hour, default_policy.start_minute) == (22, 0)
    assert (default_policy.end_hour, default_policy.end_minute) == (8, 0)
    assert default_policy.allow_urgent_bypass is True

    # Low #8: invalid timezone ValueError message & ctx.error do NOT echo untrusted input.
    from pydantic import ValidationError

    with pytest.raises(ValidationError) as tz_exc:
        QuietHoursPolicy(timezone_name="Sensitive/InvalidZone")
    for err in tz_exc.value.errors():
        assert "Sensitive/InvalidZone" not in err["msg"]
        assert "Sensitive/InvalidZone" not in str(err.get("ctx", {}))

    # Set clock to 2026-12-20 04:30 UTC == 2026-12-19 23:30 America/New_York (inside 22:00-08:00 quiet hours).
    start_dt = datetime(2026, 12, 20, 4, 30, tzinfo=timezone.utc)
    with use_fake_clock(start=start_dt.timestamp()) as clock:
        ny_policy = QuietHoursPolicy(
            timezone_name="America/New_York",
            allow_urgent_bypass=True,
            urgent_sender_allowlist=("oncall-pager@acme.com",),
        )
        assert ny_policy.is_quiet_hours() is True
        expected_release_utc = datetime(2026, 12, 20, 13, 0, tzinfo=timezone.utc)  # 08:00 EST == 13:00 UTC
        assert ny_policy.next_delivery_at() == expected_release_utc

        slack_row = ConnectorEvidence(
            evidence_id="ev-slack-1",
            owner_principal_id="op-1",
            connector_id="slack",
            connection_id="conn-slack",
            connection_revision=1,
            capability_id="slack.messages.read",
            grant_id="g-1",
            grant_revision=1,
            manifest_digest="a" * 64,
            job_id="job-1",
            data_class="channel_message",
            provenance_json=json.dumps({"workspace": "T_ACME", "channel": "C1", "ts": "1734567890.1"}),
            dedupe_digest="d-slack-1",
            content_digest="c-1",
        )
        rows = [
            slack_row,
            # Duplicate dedupe_digest -> skipped.
            slack_row,
            # Allowlisted sender -> trusted URGENT bypass during quiet hours (Low #11).
            {
                "evidence_id": "ev-m365-urgent",
                "owner_principal_id": "op-1",
                "connector_id": "m365",
                "connection_id": "conn-m365",
                "capability_id": "m365.mail.read",
                "data_class": "message_metadata",
                "provenance": {"tenant_id": "u-1", "item_id": "msg-42", "sender": "oncall-pager@acme.com"},
                "dedupe_digest": "d-m365-1",
                "summary": "eu-west primary alert",
            },
            # Low #11: Untrusted sender putting "URGENT" in body/header MUST NOT bypass quiet hours!
            {
                "evidence_id": "ev-gmail-untrusted-urgent",
                "owner_principal_id": "op-1",
                "connector_id": "gmail",
                "connection_id": "conn-gmail",
                "capability_id": "mail.messages.read",
                "data_class": "message_body",
                "provenance": {"label": "INBOX", "sender": "spammer@evil.example", "priority": "urgent"},
                "dedupe_digest": "d-gmail-1",
                "summary": "URGENT EMERGENCY P0 click here now",
            },
            # Cross-owner row -> skipped when owner_principal_id="op-1".
            {
                "evidence_id": "ev-other-owner",
                "owner_principal_id": "op-2",
                "connector_id": "gmail",
                "connection_id": "conn-g2",
                "capability_id": "mail.messages.read",
                "data_class": "message_body",
                "provenance": {"label": "INBOX"},
                "dedupe_digest": "d-gmail-1",  # Same dedupe_digest as op-1!
                "summary": "Other operator row",
            },
            # Medium #5: Ownerless rows (missing or None owner_principal_id) MUST fail closed!
            {
                "evidence_id": "ev-ownerless-none",
                "owner_principal_id": None,
                "connector_id": "slack",
                "connection_id": "conn-slack",
                "capability_id": "slack.messages.read",
                "data_class": "channel_message",
                "provenance": {"workspace": "T_ACME", "channel": "C1"},
                "dedupe_digest": "d-ownerless-1",
                "summary": "Ownerless row",
            },
            {
                "evidence_id": "ev-ownerless-missing",
                "connector_id": "slack",
                "connection_id": "conn-slack",
                "capability_id": "slack.messages.read",
                "data_class": "channel_message",
                "provenance": {"workspace": "T_ACME", "channel": "C1"},
                "dedupe_digest": "d-ownerless-2",
                "summary": "Missing owner key",
            },
            # Purged row -> skipped.
            {
                "evidence_id": "ev-purged",
                "owner_principal_id": "op-1",
                "connector_id": "slack",
                "connection_id": "conn-slack",
                "capability_id": "slack.messages.read",
                "data_class": "channel_message",
                "provenance": {"workspace": "T_ACME", "channel": "C1"},
                "dedupe_digest": "d-purged",
                "purged_at": datetime(2026, 12, 20, 4, 0, tzinfo=timezone.utc),
                "summary": "Already purged",
            },
        ]

        batch = ingest_connector_triage_items(rows, policy=ny_policy, owner_principal_id="op-1")
        assert batch.quiet_hours_active is True
        assert batch.skipped_count == 5  # duplicate + cross-owner + 2 ownerless + purged
        assert [item.evidence_id for item in batch.immediate] == ["ev-m365-urgent"]
        assert batch.immediate[0].connector_id is TriageSourceConnector.M365
        assert batch.immediate[0].urgency is TriageUrgency.URGENT
        assert batch.immediate[0].disposition is TriageDisposition.IMMEDIATE
        assert batch.immediate[0].deferred_until is None

        # Untrusted "URGENT" body was NOT promoted and stays deferred!
        assert [item.evidence_id for item in batch.deferred] == ["ev-slack-1", "ev-gmail-untrusted-urgent"]
        assert all(item.urgency is TriageUrgency.NORMAL for item in batch.deferred)
        assert all(item.disposition is TriageDisposition.DEFERRED_QUIET_HOURS for item in batch.deferred)
        assert all(item.deferred_until == expected_release_utc for item in batch.deferred)

        # Medium #5: When owner_principal_id=None, ownerless rows STILL fail closed AND op-1/op-2 sharing dedupe_digest do NOT shadow each other!
        multi_owner = ingest_connector_triage_items(rows, policy=ny_policy, owner_principal_id=None)
        admitted_ids = {item.evidence_id for item in (*multi_owner.immediate, *multi_owner.deferred)}
        assert "ev-ownerless-none" not in admitted_ids
        assert "ev-ownerless-missing" not in admitted_ids
        assert "ev-gmail-untrusted-urgent" in admitted_ids
        assert "ev-other-owner" in admitted_ids

        # With allow_urgent_bypass=False, even trusted urgent items are deferred during quiet hours.
        strict_policy = QuietHoursPolicy(
            timezone_name="America/New_York",
            allow_urgent_bypass=False,
            urgent_sender_allowlist=("oncall-pager@acme.com",),
        )
        strict_batch = ingest_connector_triage_items(rows, policy=strict_policy, owner_principal_id="op-1")
        assert strict_batch.immediate == ()
        assert len(strict_batch.deferred) == 3

        # Advance FakeClock 10.5 hours to 15:00 UTC == 10:00 EST (outside quiet hours) -> all pass immediately.
        clock.advance(10.5 * 3600)
        daytime_batch = ingest_connector_triage_items(rows, policy=ny_policy, owner_principal_id="op-1")
        assert daytime_batch.quiet_hours_active is False
        assert len(daytime_batch.immediate) == 3
        assert daytime_batch.deferred == ()
