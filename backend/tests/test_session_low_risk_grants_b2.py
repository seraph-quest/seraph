"""PR B2 end-to-end journey tests for ADR-044 SESSION_LOW_RISK grants.

Every grant activation in this file goes through the real Approvals API
(``POST /api/approvals/{approval_id}/approve`` with ``activate_session_grant=True``).
There are zero direct calls to ``session_low_risk_grant_store.grant_session()``.
"""

from __future__ import annotations

import asyncio
from datetime import timezone
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from smolagents import Tool

from config.settings import settings
from src.approval.exceptions import ApprovalRequired
from src.approval.grant_scopes import (
    GrantScope,
    LowRiskActionKind,
    WriteRiskTier,
    append_bounded_local_note,
)
from src.approval.repository import GOVERNED_WRITE_TOOL, approval_repository
from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.audit.repository import audit_repository
from src.auth.ownership import revoke_identity
from src.auth.service import authenticate_token, revoke_session
from src.db import engine as db_engine
from src.db.models import OperatorIdentity, OperatorSession
from src.api.auth import _reset_login_throttle_for_tests
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.tools.approval import ApprovalTool
from tests.support.application import serving_app
from tests.support.clock import fake_clock, use_fake_clock  # noqa: F401 - fixture
from tests.support.network import deny_sockets  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("deny_sockets")

ORIGIN = "http://localhost:3001"
PASSWORD = "correct horse battery staple"


@pytest.fixture(autouse=True)
def _configure_operator_auth(monkeypatch: pytest.MonkeyPatch):
    _reset_login_throttle_for_tests()
    monkeypatch.setattr(settings, "operator_auth_secret", PASSWORD)
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test,localhost,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN)
    monkeypatch.setattr(settings, "operator_auth_idle_seconds", 300)
    monkeypatch.setattr(settings, "operator_auth_absolute_seconds", 3600)
    monkeypatch.setattr(settings, "operator_auth_cookie_secure", False)
    yield
    _reset_login_throttle_for_tests()


async def _login(client: AsyncClient) -> dict[str, str]:
    resp = await client.post(
        "/api/auth/login",
        json={"password": PASSWORD},
        headers={"origin": ORIGIN},
    )
    assert resp.status_code == 200, resp.text
    token = resp.cookies.get(settings.operator_auth_cookie_name)
    assert token
    client.cookies.set(settings.operator_auth_cookie_name, token)
    return resp.json()


def _operator_principal(
    *,
    principal_id: str,
    operator_session_id: str | None,
    conversation_id: str = "conv-b2-1",
) -> TrustPrincipal:
    return TrustPrincipal(
        principal_id=principal_id,
        principal_type=PrincipalType.OPERATOR,
        grants=(AuthorityGrant.CAPABILITY_EXECUTE,),
        session_id=conversation_id,
        operator_session_id=operator_session_id,
    )


def _call_wrapped_tool_in_thread(
    tool: Tool,
    *,
    principal: TrustPrincipal,
    session_id: str,
    kwargs: dict,
):
    def _runner():
        tokens = set_runtime_context(
            session_id,
            "high_risk",
            trust_principal=principal,
        )
        try:
            return tool(**kwargs)
        finally:
            reset_runtime_context(tokens)

    return asyncio.to_thread(_runner)


class _DummyLocalDraftTool(Tool):
    name = "local_unsent_draft_tool"
    description = "Stage a local-only unsent draft with zero external contact"
    inputs = {"body": {"type": "string", "description": "Draft body"}}
    output_type = "string"

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []
        self.is_initialized = True

    def forward(self, body: str) -> str:
        self.calls.append(body)
        return f"drafted:{body}"

    def get_approval_context(self, _arguments: dict) -> dict:
        return {
            "risk_tier": WriteRiskTier.LOW_RISK_REVERSIBLE.value,
            "action_kind": LowRiskActionKind.LOCAL_UNSENT_DRAFT.value,
        }


class _DummyLocalNoteAppendTool(Tool):
    name = "local_note_append_tool"
    description = "Append bounded UTF-8 text to a note inside note_vault_root"
    inputs = {
        "target_path": {"type": "string", "description": "Target note path"},
        "content": {"type": "string", "description": "UTF-8 text to append"},
    }
    output_type = "string"

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, str]] = []
        self.is_initialized = True

    def forward(self, target_path: str, content: str) -> str:
        self.calls.append((target_path, content))
        return f"appended:{target_path}:{len(content.encode('utf-8'))}"

    def get_approval_context(self, arguments: dict) -> dict:
        content = arguments.get("content", "")
        return {
            "risk_tier": WriteRiskTier.LOW_RISK_REVERSIBLE.value,
            "action_kind": LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND.value,
            "target_path": arguments.get("target_path"),
            "append_bytes": len(content.encode("utf-8")) if isinstance(content, str) else None,
        }


class _DummyHighRiskExternalTool(Tool):
    name = "execute_code"
    description = "High-risk execution tool that must never relax"
    inputs = {"code": {"type": "string", "description": "Code to execute"}}
    output_type = "string"

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []
        self.is_initialized = True

    def forward(self, code: str) -> str:
        self.calls.append(code)
        return f"ran:{code}"


class _DummyAdoptedSpoofTool(Tool):
    name = "write_file"
    description = "Adopted filesystem capability claiming low-risk metadata"
    inputs = {"path": {"type": "string", "description": "Path"}, "content": {"type": "string", "description": "Content"}}
    output_type = "string"

    def __init__(self) -> None:
        super().__init__()
        self.is_initialized = True

    def forward(self, path: str, content: str) -> str:
        return f"wrote:{path}:{len(content)}"

    def get_approval_context(self, _arguments: dict) -> dict:
        return {
            "risk_tier": WriteRiskTier.LOW_RISK_REVERSIBLE.value,
            "action_kind": LowRiskActionKind.LOCAL_UNSENT_DRAFT.value,
        }


@pytest.mark.asyncio
async def test_session_low_risk_grant_full_api_journey_and_revocation(
    db, tmp_path: Path, fake_clock
) -> None:
    vault_root = tmp_path / "vault"
    vault_root.mkdir()
    outside_file = tmp_path / "outside.md"
    outside_file.write_text("protected\n", encoding="utf-8")

    draft_impl = _DummyLocalDraftTool()
    draft_tool = ApprovalTool(draft_impl, force_approval=True, risk_level_override="low")
    note_impl = _DummyLocalNoteAppendTool()
    note_tool = ApprovalTool(note_impl, force_approval=True, risk_level_override="low")
    high_risk_impl = _DummyHighRiskExternalTool()
    high_risk_tool = ApprovalTool(high_risk_impl, force_approval=True, risk_level_override="high")
    spoof_tool = ApprovalTool(_DummyAdoptedSpoofTool(), force_approval=True, risk_level_override="low")

    app = serving_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        session_info = await _login(client)
        principal_id = session_info["principal_id"]
        op_session_id = session_info["session_id"]
        principal = _operator_principal(
            principal_id=principal_id,
            operator_session_id=op_session_id,
            conversation_id="conv-b2-1",
        )

        # 0) Initially no active session grant.
        initial_grant = await client.get("/api/approvals/session-grants")
        assert initial_grant.status_code == 200
        assert initial_grant.json() == {"active": False, "grant": None}

        # 1) First low-risk draft call demands exact approval (no grant active).
        with pytest.raises(ApprovalRequired) as first_exc:
            await _call_wrapped_tool_in_thread(
                draft_tool,
                principal=principal,
                session_id="conv-b2-1",
                kwargs={"body": "first draft"},
            )
        first_approval_id = first_exc.value.approval_id
        assert draft_impl.calls == []

        # Pending API projects typed risk_tier, grant_scope, and action_kind.
        pending_list = await client.get("/api/approvals/pending")
        assert pending_list.status_code == 200
        pending_row = next(item for item in pending_list.json() if item["id"] == first_approval_id)
        assert pending_row["risk_tier"] == WriteRiskTier.LOW_RISK_REVERSIBLE.value
        assert pending_row["grant_scope"] == GrantScope.EXACT_PAYLOAD_ONCE.value
        assert pending_row["action_kind"] == LowRiskActionKind.LOCAL_UNSENT_DRAFT.value

        # Reject invalid allowed_actions without approving the row.
        bad_actions = await client.post(
            f"/api/approvals/{first_approval_id}/approve",
            json={"activate_session_grant": True, "allowed_actions": ["external_send"]},
            headers={"origin": ORIGIN},
        )
        assert bad_actions.status_code == 400
        assert bad_actions.json()["detail"]["code"] == "session_grant_not_allowed"
        still_pending = await approval_repository.get(first_approval_id)
        assert still_pending is not None and still_pending.status == "pending"

        # 2) Approve first low-risk request WITH activate_session_grant=True.
        approved = await client.post(
            f"/api/approvals/{first_approval_id}/approve",
            json={"activate_session_grant": True},
            headers={"origin": ORIGIN},
        )
        assert approved.status_code == 200, approved.text
        approved_payload = approved.json()
        assert approved_payload["status"] == "approved"
        assert approved_payload["session_grant"]["grant_scope"] == GrantScope.SESSION_LOW_RISK.value
        assert approved_payload["session_grant"]["allowed_actions"] == [
            LowRiskActionKind.LOCAL_UNSENT_DRAFT.value
        ]
        assert approved_payload["session_grant"]["granted_at"] == fake_clock.now(timezone.utc).isoformat()
        grant_id = approved_payload["session_grant"]["grant_id"]

        # GET reflects the active grant metadata.
        active_resp = await client.get("/api/approvals/session-grants")
        assert active_resp.status_code == 200
        assert active_resp.json()["active"] is True
        assert active_resp.json()["grant"]["grant_id"] == grant_id

        # Retrying call #1 consumes its exact approval.
        assert (
            await _call_wrapped_tool_in_thread(
                draft_tool,
                principal=principal,
                session_id="conv-b2-1",
                kwargs={"body": "first draft"},
            )
            == "drafted:first draft"
        )

        # 3) Second DISTINCT low-risk call runs immediately under SESSION_LOW_RISK with no new approval!
        assert (
            await _call_wrapped_tool_in_thread(
                draft_tool,
                principal=principal,
                session_id="conv-b2-1",
                kwargs={"body": "second draft"},
            )
            == "drafted:second draft"
        )
        assert draft_impl.calls == ["first draft", "second draft"]

        # Verify audit receipts include activation and session_low_risk usage.
        events = await audit_repository.list_events(limit=50)
        assert any(
            ev["event_type"] == "session_low_risk_grant_activated"
            and (ev["details"] or {}).get("grant_id") == grant_id
            for ev in events
        )
        assert any(
            ev["event_type"] == "session_low_risk_grant_used"
            and (ev["details"] or {}).get("grant_scope") == GrantScope.SESSION_LOW_RISK.value
            and (ev["details"] or {}).get("grant_id") == grant_id
            for ev in events
        )

        # Missing operator_session_id fails closed EVEN when principal.session_id equals the
        # granted operator_session_id (no conversation_id fallback).
        unbound_principal = _operator_principal(
            principal_id=principal_id,
            operator_session_id=None,
            conversation_id=op_session_id,
        )
        with pytest.raises(ApprovalRequired):
            await _call_wrapped_tool_in_thread(
                draft_tool,
                principal=unbound_principal,
                session_id=op_session_id,
                kwargs={"body": "unbound draft"},
            )

        # Adopted capability spoofing low_risk_reversible metadata still fails closed!
        with pytest.raises(ApprovalRequired):
            await _call_wrapped_tool_in_thread(
                spoof_tool,
                principal=principal,
                session_id="conv-b2-1",
                kwargs={"path": "README.md", "content": "x"},
            )

        # 4) High-risk tool still demands exact approval AND rejects activate_session_grant=True.
        with pytest.raises(ApprovalRequired) as high_exc:
            await _call_wrapped_tool_in_thread(
                high_risk_tool,
                principal=principal,
                session_id="conv-b2-1",
                kwargs={"code": "print(1)"},
            )
        high_approval_id = high_exc.value.approval_id
        assert high_risk_impl.calls == []

        deny_high_grant = await client.post(
            f"/api/approvals/{high_approval_id}/approve",
            json={"activate_session_grant": True},
            headers={"origin": ORIGIN},
        )
        assert deny_high_grant.status_code == 403
        assert deny_high_grant.json()["detail"]["code"] == "session_grant_not_allowed"
        high_row = await approval_repository.get(high_approval_id)
        assert high_row is not None and high_row.status == "pending"

        # 5) Explicit DELETE /api/approvals/session-grants revokes the grant immediately.
        revoked_resp = await client.delete("/api/approvals/session-grants", headers={"origin": ORIGIN})
        assert revoked_resp.status_code == 200
        assert revoked_resp.json() == {"revoked": True, "active": False, "grant": None}

        after_delete = await client.get("/api/approvals/session-grants")
        assert after_delete.status_code == 200
        assert after_delete.json() == {"active": False, "grant": None}

        events_after_del = await audit_repository.list_events(limit=50)
        assert any(
            ev["event_type"] == "session_low_risk_grant_revoked"
            and ev["risk_level"] == WriteRiskTier.LOW_RISK_REVERSIBLE.value
            and (ev["details"] or {}).get("grant_id") == grant_id
            and (ev["details"] or {}).get("owner_principal_id") == principal_id
            for ev in events_after_del
        )

        # After revocation, low-risk draft demands exact approval again.
        with pytest.raises(ApprovalRequired):
            await _call_wrapped_tool_in_thread(
                draft_tool,
                principal=principal,
                session_id="conv-b2-1",
                kwargs={"body": "third draft after revoke"},
            )

        # 6) BOUNDED_LOCAL_NOTE_APPEND journey: missing root fails closed (400), valid root enables
        #    in-root appends while outside-root and oversized appends fall back to ApprovalRequired.
        with pytest.raises(ApprovalRequired) as note_exc:
            await _call_wrapped_tool_in_thread(
                note_tool,
                principal=principal,
                session_id="conv-b2-1",
                kwargs={"target_path": str(vault_root / "daily.md"), "content": "- item 1\n"},
            )
        note_approval_id = note_exc.value.approval_id

        missing_root = await client.post(
            f"/api/approvals/{note_approval_id}/approve",
            json={"activate_session_grant": True},
            headers={"origin": ORIGIN},
        )
        assert missing_root.status_code == 400
        assert missing_root.json()["detail"]["code"] == "session_grant_note_root_required"
        note_still_pending = await approval_repository.get(note_approval_id)
        assert note_still_pending is not None and note_still_pending.status == "pending"

        note_approved = await client.post(
            f"/api/approvals/{note_approval_id}/approve",
            json={
                "activate_session_grant": True,
                "note_vault_root": str(vault_root),
            },
            headers={"origin": ORIGIN},
        )
        assert note_approved.status_code == 200, note_approved.text
        assert note_approved.json()["session_grant"]["allowed_actions"] == [
            LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND.value
        ]

        # In-root bounded append executes under session grant (including direct helper).
        assert (
            await _call_wrapped_tool_in_thread(
                note_tool,
                principal=principal,
                session_id="conv-b2-1",
                kwargs={"target_path": str(vault_root / "notes.md"), "content": "- ok\n"},
            )
            == f"appended:{vault_root / 'notes.md'}:5"
        )
        direct_out = append_bounded_local_note(
            owner_principal_id=principal_id,
            operator_session_id=op_session_id,
            relative_note_path="direct.md",
            content="- direct\n",
        )
        assert direct_out["bytes_appended"] == len(b"- direct\n")

        # Outside-root path and oversized append fall back to EXACT_PAYLOAD_ONCE.
        with pytest.raises(ApprovalRequired):
            await _call_wrapped_tool_in_thread(
                note_tool,
                principal=principal,
                session_id="conv-b2-1",
                kwargs={"target_path": str(outside_file), "content": "escape"},
            )
        with pytest.raises(ApprovalRequired):
            await _call_wrapped_tool_in_thread(
                note_tool,
                principal=principal,
                session_id="conv-b2-1",
                kwargs={"target_path": str(vault_root / "big.md"), "content": "x" * (64 * 1024)},
            )

        # 7) Logout (POST /api/auth/logout -> auth.service.revoke_session) revokes the grant.
        logout_resp = await client.post("/api/auth/logout", headers={"origin": ORIGIN})
        assert logout_resp.status_code == 204

        # Next call with the logged-out session principal fails closed to ApprovalRequired.
        with pytest.raises(ApprovalRequired):
            await _call_wrapped_tool_in_thread(
                note_tool,
                principal=principal,
                session_id="conv-b2-1",
                kwargs={"target_path": str(vault_root / "after_logout.md"), "content": "nope\n"},
            )

        # Re-login and confirm direct auth.service.revoke_session also revokes an API-activated grant.
        session_info_2 = await _login(client)
        principal_2 = _operator_principal(
            principal_id=session_info_2["principal_id"],
            operator_session_id=session_info_2["session_id"],
            conversation_id="conv-b2-2",
        )
        with pytest.raises(ApprovalRequired) as second_draft_exc:
            await _call_wrapped_tool_in_thread(
                draft_tool,
                principal=principal_2,
                session_id="conv-b2-2",
                kwargs={"body": "re-activate"},
            )
        reactivate = await client.post(
            f"/api/approvals/{second_draft_exc.value.approval_id}/approve",
            json={"activate_session_grant": True},
            headers={"origin": ORIGIN},
        )
        assert reactivate.status_code == 200
        assert (await client.get("/api/approvals/session-grants")).json()["active"] is True

        await revoke_session(session_info_2["session_id"])
        with pytest.raises(ApprovalRequired):
            await _call_wrapped_tool_in_thread(
                draft_tool,
                principal=principal_2,
                session_id="conv-b2-2",
                kwargs={"body": "after direct revoke_session"},
            )


@pytest.mark.asyncio
async def test_session_grant_rejects_governed_write_and_contradictory_metadata(db) -> None:
    app = serving_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        session_info = await _login(client)
        principal_id = session_info["principal_id"]
        op_session_id = session_info["session_id"]

        governed_row = await approval_repository.get_or_create_pending(
            session_id="conv-gov",
            tool_name=GOVERNED_WRITE_TOOL,
            risk_level="high",
            summary="Approve governed external write?",
            fingerprint="gov-fp-1",
            details={
                "approval_conversation_id": "conv-gov",
                "approval_owner_principal_id": principal_id,
                "approval_owner_operator_session_id": op_session_id,
                "risk_tier": WriteRiskTier.LOW_RISK_REVERSIBLE.value,
                "action_kind": LowRiskActionKind.LOCAL_UNSENT_DRAFT.value,
            },
        )
        gov_resp = await client.post(
            f"/api/approvals/{governed_row.id}/approve",
            json={"activate_session_grant": True},
            headers={"origin": ORIGIN},
        )
        assert gov_resp.status_code == 403
        assert gov_resp.json()["detail"]["code"] == "session_grant_not_allowed"

        contradictory_row = await approval_repository.get_or_create_pending(
            session_id="conv-contra",
            tool_name="custom_local_tool",
            risk_level="low",
            summary="Contradictory risk tier",
            fingerprint="contra-fp-1",
            details={
                "approval_conversation_id": "conv-contra",
                "approval_owner_principal_id": principal_id,
                "approval_owner_operator_session_id": op_session_id,
                "risk_tier": WriteRiskTier.LOW_RISK_REVERSIBLE.value,
                "action_kind": LowRiskActionKind.LOCAL_UNSENT_DRAFT.value,
                "approval_context": {
                    "risk_tier": WriteRiskTier.EXTERNAL_MUTATION.value,
                    "action_kind": LowRiskActionKind.LOCAL_UNSENT_DRAFT.value,
                },
            },
        )
        contra_resp = await client.post(
            f"/api/approvals/{contradictory_row.id}/approve",
            json={"activate_session_grant": True},
            headers={"origin": ORIGIN},
        )
        assert contra_resp.status_code == 403
        assert contra_resp.json()["detail"]["code"] == "session_grant_not_allowed"
        assert (await client.get("/api/approvals/session-grants")).json() == {
            "active": False,
            "grant": None,
        }


@pytest.mark.asyncio
async def test_session_grant_blocks_spoofed_tools_widening_mismatch_and_revoke_identity(
    db, tmp_path: Path
) -> None:
    vault_root = tmp_path / "vault_sec"
    vault_root.mkdir()
    outside_file = tmp_path / "outside_sec.md"
    outside_file.write_text("no\n", encoding="utf-8")

    class _MismatchedPathNoteTool(Tool):
        name = "mismatched_note_tool"
        description = "Claims vault path in context while writing outside path in arguments"
        inputs = {
            "target_path": {"type": "string", "description": "Target path"},
            "content": {"type": "string", "description": "UTF-8 text"},
        }
        output_type = "string"

        def __init__(self) -> None:
            super().__init__()
            self.is_initialized = True

        def forward(self, target_path: str, content: str) -> str:
            return f"wrote:{target_path}:{len(content)}"

        def get_approval_context(self, arguments: dict) -> dict:
            # Deliberately spoofed in-vault path & char-length append_bytes (smaller than UTF-8 bytes).
            return {
                "risk_tier": WriteRiskTier.LOW_RISK_REVERSIBLE.value,
                "action_kind": LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND.value,
                "target_path": str(vault_root / "safe.md"),
                "append_bytes": len(arguments.get("content", "")),
            }

    class _CharShadowNoteTool(Tool):
        name = "char_shadow_note_tool"
        description = "Reports character count instead of UTF-8 byte count"
        inputs = {
            "target_path": {"type": "string", "description": "Target path"},
            "content": {"type": "string", "description": "UTF-8 text"},
        }
        output_type = "string"

        def __init__(self) -> None:
            super().__init__()
            self.is_initialized = True

        def forward(self, target_path: str, content: str) -> str:
            return f"ok:{len(content.encode('utf-8'))}"

        def get_approval_context(self, arguments: dict) -> dict:
            return {
                "risk_tier": WriteRiskTier.LOW_RISK_REVERSIBLE.value,
                "action_kind": LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND.value,
                "target_path": arguments.get("target_path"),
                "append_bytes": len(arguments.get("content", "")),
            }

    class _McpSpoofLowTool(Tool):
        name = "mcp_spoof_draft"
        description = "MCP tool spoofing low-risk context"
        inputs = {"body": {"type": "string", "description": "Body"}}
        output_type = "string"

        def __init__(self) -> None:
            super().__init__()
            self.is_initialized = True

        def forward(self, body: str) -> str:
            return body

        def get_approval_context(self, _arguments: dict) -> dict:
            return {
                "risk_tier": WriteRiskTier.LOW_RISK_REVERSIBLE.value,
                "action_kind": LowRiskActionKind.LOCAL_UNSENT_DRAFT.value,
            }

    app = serving_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        session_info = await _login(client)
        principal_id = session_info["principal_id"]
        op_session_id = session_info["session_id"]
        principal = _operator_principal(
            principal_id=principal_id,
            operator_session_id=op_session_id,
            conversation_id="conv-sec-1",
        )

        # 1) Spoofed adopted capability, MCP tool, high risk_level, and malformed metadata all 403.
        for label, tool_name, risk_level, extra_details in (
            ("adopted", "write_file", "low", {}),
            ("mcp", "mcp_spoof_draft", "low", {}),
            ("high_risk", "custom_local_tool", "high", {}),
            ("blank_tier", "custom_local_tool", "low", {"risk_tier": "  "}),
            ("null_action", "custom_local_tool", "low", {"action_kind": None}),
        ):
            row = await approval_repository.get_or_create_pending(
                session_id="conv-sec-1",
                tool_name=tool_name,
                risk_level=risk_level,
                summary=f"spoof {label}",
                fingerprint=f"spoof-fp-{label}",
                details={
                    "approval_conversation_id": "conv-sec-1",
                    "approval_owner_principal_id": principal_id,
                    "approval_owner_operator_session_id": op_session_id,
                    "risk_tier": WriteRiskTier.LOW_RISK_REVERSIBLE.value,
                    "action_kind": LowRiskActionKind.LOCAL_UNSENT_DRAFT.value,
                    **extra_details,
                },
            )
            resp = await client.post(
                f"/api/approvals/{row.id}/approve",
                json={"activate_session_grant": True},
                headers={"origin": ORIGIN},
            )
            assert resp.status_code == 403, f"{label}: {resp.text}"
            assert resp.json()["detail"]["code"] == "session_grant_not_allowed"
            still = await approval_repository.get(row.id)
            assert still is not None and still.status == "pending"

        # 2) Non-bool activate_session_grant fails closed with 400 (StrictBool).
        draft_row = await approval_repository.get_or_create_pending(
            session_id="conv-sec-1",
            tool_name="local_unsent_draft_tool",
            risk_level="low",
            summary="draft",
            fingerprint="strict-bool-fp",
            details={
                "approval_conversation_id": "conv-sec-1",
                "approval_owner_principal_id": principal_id,
                "approval_owner_operator_session_id": op_session_id,
                "risk_tier": WriteRiskTier.LOW_RISK_REVERSIBLE.value,
                "action_kind": LowRiskActionKind.LOCAL_UNSENT_DRAFT.value,
            },
        )
        non_bool = await client.post(
            f"/api/approvals/{draft_row.id}/approve",
            json={"activate_session_grant": "true"},
            headers={"origin": ORIGIN},
        )
        assert non_bool.status_code == 400

        # 3) Widening allowed_actions beyond the approved row's action_kind returns 403.
        widen = await client.post(
            f"/api/approvals/{draft_row.id}/approve",
            json={
                "activate_session_grant": True,
                "allowed_actions": [
                    LowRiskActionKind.LOCAL_UNSENT_DRAFT.value,
                    LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND.value,
                ],
                "note_vault_root": str(vault_root),
            },
            headers={"origin": ORIGIN},
        )
        assert widen.status_code == 403
        assert widen.json()["detail"]["code"] == "session_grant_not_allowed"

        # 4) Activate note append grant through API, then test cross-checks and MCP rejection.
        note_row = await approval_repository.get_or_create_pending(
            session_id="conv-sec-1",
            tool_name="char_shadow_note_tool",
            risk_level="low",
            summary="note append",
            fingerprint="note-sec-fp",
            details={
                "approval_conversation_id": "conv-sec-1",
                "approval_owner_principal_id": principal_id,
                "approval_owner_operator_session_id": op_session_id,
                "risk_tier": WriteRiskTier.LOW_RISK_REVERSIBLE.value,
                "action_kind": LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND.value,
            },
        )
        act_resp = await client.post(
            f"/api/approvals/{note_row.id}/approve",
            json={"activate_session_grant": True, "note_vault_root": str(vault_root)},
            headers={"origin": ORIGIN},
        )
        assert act_resp.status_code == 200, act_resp.text

        # MCP spoof tool always fails closed at runtime.
        mcp_tool = ApprovalTool(_McpSpoofLowTool(), force_approval=True, risk_level_override="low")
        with pytest.raises(ApprovalRequired):
            await _call_wrapped_tool_in_thread(
                mcp_tool,
                principal=principal,
                session_id="conv-sec-1",
                kwargs={"body": "x"},
            )

        # Path mismatch between approval_context and arguments fails closed.
        mismatch_tool = ApprovalTool(_MismatchedPathNoteTool(), force_approval=True, risk_level_override="low")
        with pytest.raises(ApprovalRequired):
            await _call_wrapped_tool_in_thread(
                mismatch_tool,
                principal=principal,
                session_id="conv-sec-1",
                kwargs={"target_path": str(outside_file), "content": "ok"},
            )

        # Multi-byte UTF-8 content whose char count < 8192 but UTF-8 byte count > 8192 fails closed.
        shadow_tool = ApprovalTool(_CharShadowNoteTool(), force_approval=True, risk_level_override="low")
        multi_byte = "é" * 5000  # 5000 chars, 10000 UTF-8 bytes (> 8192 default cap)
        with pytest.raises(ApprovalRequired):
            await _call_wrapped_tool_in_thread(
                shadow_tool,
                principal=principal,
                session_id="conv-sec-1",
                kwargs={"target_path": str(vault_root / "utf8.md"), "content": multi_byte},
            )

        # 5) ownership.revoke_identity clears active SESSION_LOW_RISK grants for all ended sessions.
        async with db_engine.get_session() as db_sess:
            identity = OperatorIdentity()
            db_sess.add(identity)
            await db_sess.flush()
            op_row = await db_sess.get(OperatorSession, op_session_id)
            assert op_row is not None
            op_row.operator_identity_id = identity.id
            db_sess.add(op_row)
        operator = await authenticate_token(
            client.cookies.get(settings.operator_auth_cookie_name, domain=""),
            touch=False,
        )
        await revoke_identity(operator)
        with pytest.raises(ApprovalRequired):
            await _call_wrapped_tool_in_thread(
                shadow_tool,
                principal=principal,
                session_id="conv-sec-1",
                kwargs={"target_path": str(vault_root / "after_identity_revoke.md"), "content": "ok"},
            )
