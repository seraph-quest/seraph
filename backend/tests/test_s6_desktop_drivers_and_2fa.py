"""Release 3 S6 tests: #1676 hardening, #1315 daemon accessibility bridge, and #1316 paired-phone 2FA handoff."""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
import stat
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.approvals import router as approvals_router
from src.api.desktop_control import (
    get_desktop_control_service,
    router as desktop_router,
    set_desktop_control_service,
)
from src.approval.repository import approval_repository
from src.auth.service import AuthenticatedOperator
from src.browser.dedicated_profile import (
    DedicatedBrowserProfileState,
    DedicatedProfileError,
    dedicated_browser_profile_service,
)
from src.browser.phone_handoff import (
    BrowserPhoneHandoffError,
    HandoffReason,
    HandoffResolution,
    HandoffStatus,
    PhoneHandoffDeliveryStatus,
    PhoneHandoffNotificationPayload,
    browser_phone_handoff_service,
)
from src.db.engine import get_session
from src.db.models import OperatorIdentity, OperatorSession
from src.desktop_control import (
    DESKTOP_CONTROL_APPROVAL_SECRET_VAULT_KEY,
    DESKTOP_CONTROL_CAPABILITY,
    DESKTOP_CONTROL_SECRET_OWNER,
    AccessibilityNode,
    AccessibilityTreeSnapshot,
    DaemonAccessibilityAdapter,
    DesktopActionKind,
    DesktopActionRequest,
    DesktopControlError,
    DesktopControlErrorCode,
    DesktopControlService,
    DesktopDriverMode,
    DesktopGrantScope,
    DesktopLedgerStatus,
    DesktopRpcMethod,
    FakeAccessibilityAdapter,
    InputLaneState,
    bind_desktop_operator,
    compute_approval_token,
    load_or_create_vault_approval_secret,
)
from src.desktop_control.models import DesktopApprovalRequestPayload
from src.nodes.mesh import (
    DeviceMeshSnapshot,
    MeshNodeKind,
    MeshNodeStatus,
    MeshNodeSummary,
    MeshPlatform,
    dispatch_desktop_rpc_to_node,
)
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.tools.vault_tools import store_secret
from src.utils.clock import get_clock
from src.vault.repository import vault_repository
from tests.support.clock import fake_clock  # noqa: F401 - fixture
from tests.support.network import deny_sockets  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("deny_sockets")


def _make_operator(
    principal_id: str = "op:alice",
    session_id: str = "sess-alice",
    identity_id: str = "ident-alice",
) -> AuthenticatedOperator:
    now = get_clock().now(timezone.utc)
    principal = TrustPrincipal(
        principal_id=principal_id,
        principal_type=PrincipalType.OPERATOR,
        session_id=session_id,
        operator_session_id=session_id,
        authenticated=True,
        revoked=False,
        grants=frozenset({AuthorityGrant.CAPABILITY_EXECUTE}),
    )
    return AuthenticatedOperator(
        principal=principal,
        session_id=session_id,
        idle_expires_at=now + timedelta(hours=1),
        absolute_expires_at=now + timedelta(hours=8),
        operator_identity_id=identity_id,
    )


def _sample_tree() -> AccessibilityTreeSnapshot:
    return AccessibilityTreeSnapshot(
        app_id="com.example.notes",
        window_title="Scratch Note",
        nodes=(
            AccessibilityNode(element_id="editor-1", role="textbox", label="Body"),
            AccessibilityNode(element_id="save-1", role="button", label="Save"),
        ),
    )


def _desktop_mesh_snapshot(
    *,
    online: bool = True,
    paired: bool = True,
    revoked: bool = False,
    with_capability: bool = True,
) -> DeviceMeshSnapshot:
    caps = ("media.ingest", DESKTOP_CONTROL_CAPABILITY) if with_capability else ("media.ingest",)
    node = MeshNodeSummary(
        node_id="mac-studio-1",
        label="Mac Studio",
        kind=MeshNodeKind.DESKTOP_DAEMON,
        platform=MeshPlatform.MACOS,
        status=MeshNodeStatus.ONLINE if online else MeshNodeStatus.OFFLINE,
        paired=paired,
        revoked=revoked,
        can_dispatch=paired and not revoked,
        can_revoke=paired and not revoked,
        action_authority=online and paired and not revoked,
        capabilities=caps,
        last_seen_at="2026-12-20T08:00:00Z",
    )
    return DeviceMeshSnapshot(
        generated_at="2026-12-20T08:00:00Z",
        nodes=(node,),
        online_count=1 if online else 0,
        total_count=1,
    )


def _phone_mesh_snapshot(*, paired: bool = True, revoked: bool = False) -> DeviceMeshSnapshot:
    if not paired:
        return DeviceMeshSnapshot(
            generated_at="2026-12-20T08:00:00Z",
            nodes=(),
            online_count=0,
            total_count=0,
        )
    phone = MeshNodeSummary(
        node_id="phone:pairing-11111111111111111111111111111111",
        label="Alice iPhone",
        kind=MeshNodeKind.COACH_PHONE,
        platform=MeshPlatform.IOS,
        status=MeshNodeStatus.ONLINE if not revoked else MeshNodeStatus.REVOKED,
        paired=not revoked,
        revoked=revoked,
        can_dispatch=False,
        can_revoke=not revoked,
        action_authority=False,
        capabilities=("coach.use", "voice.chat"),
        last_seen_at="2026-12-20T08:00:00Z",
        pairing_id="pairing-11111111111111111111111111111111",
    )
    return DeviceMeshSnapshot(
        generated_at="2026-12-20T08:00:00Z",
        nodes=(phone,),
        online_count=0 if revoked else 1,
        total_count=1,
    )


@pytest.mark.asyncio
async def test_vault_backed_approval_secret_survives_restart_and_rejects_tampering(
    async_db,
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr("config.settings.settings.workspace_dir", str(tmp_path))
    ledger_path = tmp_path / "desktop_control" / "ledger.sqlite3"
    adapter = FakeAccessibilityAdapter({"com.example.notes": _sample_tree()})

    svc1 = DesktopControlService(
        ledger_path=ledger_path,
        secret_provider=load_or_create_vault_approval_secret,
        adapter=adapter,
    )
    secret1 = await svc1.ensure_approval_secret()
    assert len(secret1) == 32

    # Key is stored in vault under reserved system owner and never listed for human operators.
    stored_hex = await vault_repository.get(
        DESKTOP_CONTROL_APPROVAL_SECRET_VAULT_KEY,
        owner_principal_id=DESKTOP_CONTROL_SECRET_OWNER,
    )
    assert stored_hex == secret1.hex()
    assert await vault_repository.list_keys(owner_principal_id="op:alice") == []

    # Simulate process restart: new service instance loads the exact same secret from vault.
    svc2 = DesktopControlService(
        ledger_path=ledger_path,
        secret_provider=load_or_create_vault_approval_secret,
        adapter=adapter,
    )
    secret2 = await svc2.ensure_approval_secret()
    assert secret2 == secret1

    # Token computed before restart validates after restart; tampered/expired tokens fail closed.
    exp = int(get_clock().now(timezone.utc).timestamp()) + 120
    token = compute_approval_token(
        secret=secret1,
        owner_principal_id="op:alice",
        app_id="com.example.notes",
        action_kind=DesktopActionKind.CLICK,
        element_id="save-1",
        text="",
        idempotency_key="restart-click-1",
        expires_at=exp,
    )
    svc2.toggle("op:alice", enabled=True)
    svc2.set_grants(
        "op:alice",
        [DesktopGrantScope(app_id="com.example.notes", allowed_actions=(DesktopActionKind.CLICK,))],
    )

    tampered = "0" * 64 if token != "0" * 64 else "1" * 64
    with pytest.raises(DesktopControlError) as bad_exc:
        await svc2.act(
            "op:alice",
            DesktopActionRequest(
                app_id="com.example.notes",
                action_kind=DesktopActionKind.CLICK,
                element_id="save-1",
                idempotency_key="restart-click-1",
                approval_token=tampered,
                approval_expires_at=exp,
            ),
        )
    assert bad_exc.value.code == DesktopControlErrorCode.APPROVAL_MISMATCH

    entry = await svc2.act(
        "op:alice",
        DesktopActionRequest(
            app_id="com.example.notes",
            action_kind=DesktopActionKind.CLICK,
            element_id="save-1",
            idempotency_key="restart-click-1",
            approval_token=token,
            approval_expires_at=exp,
        ),
    )
    assert entry.status == DesktopLedgerStatus.EXECUTED

    # Vault failure fails closed with 503 (never silently falls back to ephemeral secret).
    async def broken_vault() -> bytes:
        raise DesktopControlError(
            DesktopControlErrorCode.APPROVAL_SECRET_UNAVAILABLE,
            "Vault unavailable",
            status_code=503,
        )

    svc_broken = DesktopControlService(
        ledger_path=tmp_path / "broken.sqlite3",
        secret_provider=broken_vault,
        adapter=adapter,
    )
    with pytest.raises(DesktopControlError) as vault_exc:
        await svc_broken.ensure_approval_secret()
    assert vault_exc.value.status_code == 503
    assert vault_exc.value.code == DesktopControlErrorCode.APPROVAL_SECRET_UNAVAILABLE

    # Default process singleton wires vault secret + DaemonAccessibilityAdapter (fail-closed when unpaired).
    set_desktop_control_service(None)
    try:
        default_svc = get_desktop_control_service()
        assert await default_svc.ensure_approval_secret() == secret1
        assert default_svc.status("op:alice").driver_mode == DesktopDriverMode.UNCONFIGURED
    finally:
        set_desktop_control_service(None)


@pytest.mark.asyncio
async def test_approval_repository_mint_seam_single_use_expiry_and_isolation(
    async_db,
    tmp_path: Path,
    monkeypatch,
    fake_clock,
) -> None:
    monkeypatch.setattr("config.settings.settings.workspace_dir", str(tmp_path))
    adapter = FakeAccessibilityAdapter({"com.example.notes": _sample_tree()})
    svc = DesktopControlService(
        ledger_path=tmp_path / "mint-ledger.sqlite3",
        secret_provider=load_or_create_vault_approval_secret,
        adapter=adapter,
    )
    set_desktop_control_service(svc)

    active_operator = _make_operator("op:alice", "sess-alice")
    app = FastAPI()

    @app.middleware("http")
    async def attach(request, call_next):
        request.state.operator = active_operator
        return await call_next(request)

    app.include_router(desktop_router, prefix="/api")
    client = TestClient(app)

    try:
        assert client.post("/api/desktop-control/toggle", json={"enabled": True}).status_code == 200
        assert client.put(
            "/api/desktop-control/grants",
            json={
                "grants": [
                    {
                        "app_id": "com.example.notes",
                        "allowed_actions": ["click", "type_text"],
                    }
                ]
            },
        ).status_code == 200

        req_resp = client.post(
            "/api/desktop-control/approvals/request",
            json={
                "app_id": "com.example.notes",
                "action_kind": "type_text",
                "element_id": "editor-1",
                "text": "top-secret-note-body",
                "idempotency_key": "mint-type-1",
                "ttl_seconds": 120,
            },
        )
        assert req_resp.status_code == 200, req_resp.text
        assert req_resp.headers["cache-control"] == "no-store"
        approval_id = req_resp.json()["approval_id"]

        # Plaintext typed secret MUST NOT be persisted in ApprovalRequest.details_json.
        stored_row = await approval_repository.get(approval_id)
        assert stored_row is not None
        assert "top-secret-note-body" not in (stored_row.details_json or "")
        assert hashlib.sha256(b"top-secret-note-body").hexdigest() in (stored_row.details_json or "")

        # Unapproved (pending) row fails closed.
        pending_mint = client.post(
            "/api/desktop-control/approvals/mint",
            json={
                "approval_id": approval_id,
                "app_id": "com.example.notes",
                "action_kind": "type_text",
                "element_id": "editor-1",
                "text": "top-secret-note-body",
                "idempotency_key": "mint-type-1",
            },
        )
        assert pending_mint.status_code == 403
        assert pending_mint.json()["detail"]["code"] == DesktopControlErrorCode.APPROVAL_REQUIRED.value

        # Operator approves the pending request in src/approval/.
        resolved = await approval_repository.resolve(approval_id, "approved")
        assert resolved is not None and resolved.status == "approved"

        # Cross-operator mint attempt fails closed (and does not consume Alice's approval).
        active_operator = _make_operator("op:bob", "sess-bob")
        cross_mint = client.post(
            "/api/desktop-control/approvals/mint",
            json={
                "approval_id": approval_id,
                "app_id": "com.example.notes",
                "action_kind": "type_text",
                "element_id": "editor-1",
                "text": "top-secret-note-body",
                "idempotency_key": "mint-type-1",
            },
        )
        assert cross_mint.status_code == 403
        active_operator = _make_operator("op:alice", "sess-alice")

        # Tampered element_id fails closed and leaves approval unconsumed.
        bad_elem = client.post(
            "/api/desktop-control/approvals/mint",
            json={
                "approval_id": approval_id,
                "app_id": "com.example.notes",
                "action_kind": "type_text",
                "element_id": "save-1",
                "text": "top-secret-note-body",
                "idempotency_key": "mint-type-1",
            },
        )
        assert bad_elem.status_code == 403
        assert bad_elem.json()["detail"]["code"] == DesktopControlErrorCode.APPROVAL_MISMATCH.value

        # Exact operator mint succeeds once and consumes the ApprovalRequest.
        mint_resp = client.post(
            "/api/desktop-control/approvals/mint",
            json={
                "approval_id": approval_id,
                "app_id": "com.example.notes",
                "action_kind": "type_text",
                "element_id": "editor-1",
                "text": "top-secret-note-body",
                "idempotency_key": "mint-type-1",
            },
        )
        assert mint_resp.status_code == 200, mint_resp.text
        assert mint_resp.headers["cache-control"] == "no-store"
        minted = mint_resp.json()

        # Replaying mint on the same approval_id fails closed.
        replay_mint = client.post(
            "/api/desktop-control/approvals/mint",
            json={
                "approval_id": approval_id,
                "app_id": "com.example.notes",
                "action_kind": "type_text",
                "element_id": "editor-1",
                "text": "top-secret-note-body",
                "idempotency_key": "mint-type-1",
            },
        )
        assert replay_mint.status_code == 403
        assert replay_mint.json()["detail"]["code"] == DesktopControlErrorCode.APPROVAL_REPLAYED.value

        # Executing act with minted token succeeds once; replaying act fails closed with 409.
        act_payload = {
            "app_id": "com.example.notes",
            "action_kind": "type_text",
            "element_id": "editor-1",
            "text": "top-secret-note-body",
            "idempotency_key": "mint-type-1",
            "approval_token": minted["approval_token"],
            "approval_expires_at": minted["approval_expires_at"],
        }
        act_resp = client.post("/api/desktop-control/act", json=act_payload)
        assert act_resp.status_code == 200, act_resp.text
        assert act_resp.json()["status"] == "executed"

        act_replay = client.post("/api/desktop-control/act", json=act_payload)
        assert act_replay.status_code == 409
        assert act_replay.json()["detail"]["code"] == DesktopControlErrorCode.ACTION_ALREADY_RECORDED.value

        # Expired approved row fails closed on mint.
        exp_req = client.post(
            "/api/desktop-control/approvals/request",
            json={
                "app_id": "com.example.notes",
                "action_kind": "click",
                "element_id": "save-1",
                "idempotency_key": "mint-exp-1",
                "ttl_seconds": 30,
            },
        )
        exp_id = exp_req.json()["approval_id"]
        assert (await approval_repository.resolve(exp_id, "approved")) is not None
        fake_clock.advance(45)
        expired_mint = client.post(
            "/api/desktop-control/approvals/mint",
            json={
                "approval_id": exp_id,
                "app_id": "com.example.notes",
                "action_kind": "click",
                "element_id": "save-1",
                "idempotency_key": "mint-exp-1",
            },
        )
        assert expired_mint.status_code == 403
        assert expired_mint.json()["detail"]["code"] == DesktopControlErrorCode.APPROVAL_EXPIRED.value
    finally:
        set_desktop_control_service(None)


@pytest.mark.asyncio
async def test_cancelled_error_offloads_ledger_update_without_stalling_revoke(tmp_path: Path) -> None:
    secret = b"s6-cancel-nonblocking-secret-0123456789"
    ledger_path = tmp_path / "cancel.sqlite3"
    adapter = FakeAccessibilityAdapter({"com.example.notes": _sample_tree()})
    adapter.entered = asyncio.Event()
    adapter.gate = asyncio.Event()

    svc = DesktopControlService(
        ledger_path=ledger_path,
        approval_secret=secret,
        adapter=adapter,
    )
    svc.toggle("op:alice", enabled=True)
    svc.set_grants(
        "op:alice",
        [DesktopGrantScope(app_id="com.example.notes", allowed_actions=(DesktopActionKind.CLICK,))],
    )

    # Gate _update_ledger on a threading.Event so we prove the event loop stays responsive
    # and emergency revoke completes immediately BEFORE _update_ledger finishes!
    entered_update = threading.Event()
    release_update = threading.Event()
    original_update = svc._update_ledger

    def gated_update(*args, **kwargs):
        entered_update.set()
        release_update.wait(timeout=5.0)
        return original_update(*args, **kwargs)

    svc._update_ledger = gated_update  # type: ignore[method-assign]

    exp = int(get_clock().now(timezone.utc).timestamp()) + 120
    tok = compute_approval_token(
        secret=secret,
        owner_principal_id="op:alice",
        app_id="com.example.notes",
        action_kind=DesktopActionKind.CLICK,
        element_id="save-1",
        text="",
        idempotency_key="cancel-nonblock-1",
        expires_at=exp,
    )
    req = DesktopActionRequest(
        app_id="com.example.notes",
        action_kind=DesktopActionKind.CLICK,
        element_id="save-1",
        idempotency_key="cancel-nonblock-1",
        approval_token=tok,
        approval_expires_at=exp,
    )
    task = asyncio.create_task(svc.act("op:alice", req))
    await adapter.entered.wait()
    task.cancel()

    # Wait asynchronously (via thread) until the cancelled handler entered _update_ledger off-loop.
    await asyncio.to_thread(entered_update.wait, 5.0)
    assert entered_update.is_set()

    # Event loop is NOT stalled: emergency revoke executes immediately while _update_ledger is blocked!
    svc.revoke("op:alice")
    assert svc.status("op:alice").lane_state == InputLaneState.REVOKED

    release_update.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Now also verify real SQLite BEGIN EXCLUSIVE contention leaves RECORDED row durable as in-doubt
    # and finishes cleanly without blocking forever.
    svc._update_ledger = original_update  # type: ignore[method-assign]
    svc.reset_lane("op:alice")
    svc.toggle("op:alice", enabled=True)
    svc.set_grants(
        "op:alice",
        [DesktopGrantScope(app_id="com.example.notes", allowed_actions=(DesktopActionKind.CLICK,))],
    )
    adapter.entered = asyncio.Event()
    adapter.gate = asyncio.Event()
    tok2 = compute_approval_token(
        secret=secret,
        owner_principal_id="op:alice",
        app_id="com.example.notes",
        action_kind=DesktopActionKind.CLICK,
        element_id="save-1",
        text="",
        idempotency_key="cancel-contended-2",
        expires_at=exp,
    )
    task2 = asyncio.create_task(
        svc.act(
            "op:alice",
            req.model_copy(update={"idempotency_key": "cancel-contended-2", "approval_token": tok2}),
        )
    )
    await adapter.entered.wait()
    locker = sqlite3.connect(str(ledger_path), isolation_level=None)
    try:
        locker.execute("BEGIN EXCLUSIVE")
        task2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task2
    finally:
        if locker.in_transaction:
            locker.execute("ROLLBACK")
        locker.close()

    # Write-ahead RECORDED row stays durable so the ambiguous action is never replayed.
    assert svc.status("op:alice").in_doubt_count >= 1
    with pytest.raises(DesktopControlError) as replay_exc:
        await svc.act(
            "op:alice",
            req.model_copy(update={"idempotency_key": "cancel-contended-2", "approval_token": tok2}),
        )
    assert replay_exc.value.code == DesktopControlErrorCode.ACTION_ALREADY_RECORDED


@pytest.mark.asyncio
async def test_wal_and_shm_sidecars_tightened_to_0600_while_open(tmp_path: Path) -> None:
    secret = b"s6-wal-sidecar-mode-secret-0123456789"
    ledger_path = tmp_path / "wal_mode" / "ledger.sqlite3"
    adapter = FakeAccessibilityAdapter({"com.example.notes": _sample_tree()})
    svc = DesktopControlService(
        ledger_path=ledger_path,
        approval_secret=secret,
        adapter=adapter,
    )
    svc.toggle("op:alice", enabled=True)
    svc.set_grants(
        "op:alice",
        [DesktopGrantScope(app_id="com.example.notes", allowed_actions=(DesktopActionKind.CLICK,))],
    )

    # Hold a second reader connection open so SQLite keeps -wal and -shm sidecars alive on disk.
    holder = sqlite3.connect(str(ledger_path))
    try:
        holder.execute("SELECT COUNT(*) FROM desktop_control_ledger").fetchone()
        wal_path = Path(f"{ledger_path}-wal")
        shm_path = Path(f"{ledger_path}-shm")

        exp = int(get_clock().now(timezone.utc).timestamp()) + 120
        tok = compute_approval_token(
            secret=secret,
            owner_principal_id="op:alice",
            app_id="com.example.notes",
            action_kind=DesktopActionKind.CLICK,
            element_id="save-1",
            text="",
            idempotency_key="wal-perm-1",
            expires_at=exp,
        )
        await svc.act(
            "op:alice",
            DesktopActionRequest(
                app_id="com.example.notes",
                action_kind=DesktopActionKind.CLICK,
                element_id="save-1",
                idempotency_key="wal-perm-1",
                approval_token=tok,
                approval_expires_at=exp,
            ),
        )
        assert wal_path.exists()
        assert shm_path.exists()
        assert stat.S_IMODE(ledger_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(wal_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(shm_path.stat().st_mode) == 0o600
    finally:
        holder.close()


@pytest.mark.asyncio
async def test_daemon_accessibility_adapter_dispatch_focus_halt_preview_and_kill_switch(
    tmp_path: Path,
) -> None:
    secret = b"s6-daemon-adapter-secret-0123456789ab"
    dispatched_calls: list[tuple[str, DesktopRpcMethod, dict[str, Any]]] = []
    next_response: dict[str, Any] = {}

    async def fake_dispatcher(
        node: MeshNodeSummary,
        method: DesktopRpcMethod,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        dispatched_calls.append((node.node_id, method, dict(params)))
        return dict(next_response)

    # 1. Fail-closed (503) when desktop daemon lacks desktop_control opt-in capability.
    unopted_adapter = DaemonAccessibilityAdapter(
        mesh_provider=lambda: _desktop_mesh_snapshot(online=True, with_capability=False),
        dispatcher=fake_dispatcher,
    )
    assert unopted_adapter.available is False
    assert unopted_adapter.driver_mode == DesktopDriverMode.UNCONFIGURED
    with pytest.raises(DesktopControlError) as unopt_exc:
        await unopted_adapter.read_tree("com.example.notes")
    assert unopt_exc.value.status_code == 503
    assert unopt_exc.value.code == DesktopControlErrorCode.ADAPTER_UNAVAILABLE

    # 2. Paired online daemon with desktop_control capability dispatches read_tree & actions.
    adapter = DaemonAccessibilityAdapter(
        mesh_provider=lambda: _desktop_mesh_snapshot(online=True, with_capability=True),
        dispatcher=fake_dispatcher,
    )
    svc = DesktopControlService(
        ledger_path=tmp_path / "daemon-ledger.sqlite3",
        approval_secret=secret,
        adapter=adapter,
    )
    st = svc.status("op:alice")
    assert st.adapter_available is True
    assert st.driver_mode == DesktopDriverMode.PAIRED_DAEMON
    assert st.paired_node_id == "mac-studio-1"
    assert st.paired_node_platform == "macos"

    svc.toggle("op:alice", enabled=True)
    svc.set_grants(
        "op:alice",
        [
            DesktopGrantScope(
                app_id="com.example.notes",
                allowed_actions=(DesktopActionKind.READ_TREE, DesktopActionKind.CLICK, DesktopActionKind.TYPE_TEXT),
            )
        ],
    )

    next_response.clear()
    next_response.update(
        {
            "status": "ok",
            "result": {
                "app_id": "com.example.notes",
                "window_title": "Notes",
                "nodes": [
                    {
                        "element_id": "delete-item-1",
                        "role": "AXButton",
                        "label": "Delete",
                        "enabled": True,
                        "bounds": {"x": 10.0, "y": 20.0, "width": 80.0, "height": 28.0},
                        "children": [],
                    }
                ],
            },
        }
    )
    tree = await svc.read_tree("op:alice", "com.example.notes")
    assert tree.nodes[0].bounds is not None
    assert tree.nodes[0].bounds.width == 80.0
    assert dispatched_calls[-1][0] == "mac-studio-1"
    assert dispatched_calls[-1][1] == DesktopRpcMethod.READ_TREE

    # 3. Destructive action without screenshot_preview_sha256 fails closed before dispatch/ledger.
    exp = int(get_clock().now(timezone.utc).timestamp()) + 120
    tok_no_preview = compute_approval_token(
        secret=secret,
        owner_principal_id="op:alice",
        app_id="com.example.notes",
        action_kind=DesktopActionKind.CLICK,
        element_id="delete-item-1",
        text="",
        idempotency_key="destr-no-preview",
        expires_at=exp,
        destructive=True,
    )
    with pytest.raises(DesktopControlError) as prev_exc:
        await svc.act(
            "op:alice",
            DesktopActionRequest(
                app_id="com.example.notes",
                action_kind=DesktopActionKind.CLICK,
                element_id="delete-item-1",
                idempotency_key="destr-no-preview",
                approval_token=tok_no_preview,
                approval_expires_at=exp,
                destructive=True,
            ),
        )
    assert prev_exc.value.status_code == 403
    assert prev_exc.value.code == DesktopControlErrorCode.SCREENSHOT_PREVIEW_REQUIRED
    assert svc.list_ledger("op:alice") == ()

    # 4. Destructive action WITH verified screenshot preview executes cleanly.
    preview_sha = hashlib.sha256(b"png-preview-bytes").hexdigest()
    svc.register_screenshot_preview("op:alice", preview_sha)
    tok_preview = compute_approval_token(
        secret=secret,
        owner_principal_id="op:alice",
        app_id="com.example.notes",
        action_kind=DesktopActionKind.CLICK,
        element_id="delete-item-1",
        text="",
        idempotency_key="destr-with-preview",
        expires_at=exp,
        destructive=True,
        screenshot_preview_sha256=preview_sha,
    )
    next_response.clear()
    next_response.update(
        {
            "status": "ok",
            "result": {
                "app_id": "com.example.notes",
                "action_kind": "click",
                "element_id": "delete-item-1",
                "idempotency_key": "destr-with-preview",
                "executed": True,
                "frontmost_app_verified": "com.example.notes",
                "chars_typed": 0,
            },
        }
    )
    entry = await svc.act(
        "op:alice",
        DesktopActionRequest(
            app_id="com.example.notes",
            action_kind=DesktopActionKind.CLICK,
            element_id="delete-item-1",
            idempotency_key="destr-with-preview",
            approval_token=tok_preview,
            approval_expires_at=exp,
            destructive=True,
            screenshot_preview_sha256=preview_sha,
        ),
    )
    assert entry.status == DesktopLedgerStatus.EXECUTED
    assert dispatched_calls[-1][2]["screenshot_preview_sha256"] == preview_sha

    # 5. Daemon focus_changed_abort fails closed with 409 and records FAILED ledger reason.
    next_response.clear()
    next_response.update(
        {
            "status": "error",
            "code": "focus_changed_abort",
            "message": "focus shifted to com.apple.Terminal",
        }
    )
    tok_focus = compute_approval_token(
        secret=secret,
        owner_principal_id="op:alice",
        app_id="com.example.notes",
        action_kind=DesktopActionKind.TYPE_TEXT,
        element_id="editor-1",
        text="hello",
        idempotency_key="focus-abort-1",
        expires_at=exp,
    )
    with pytest.raises(DesktopControlError) as focus_exc:
        await svc.act(
            "op:alice",
            DesktopActionRequest(
                app_id="com.example.notes",
                action_kind=DesktopActionKind.TYPE_TEXT,
                element_id="editor-1",
                text="hello",
                idempotency_key="focus-abort-1",
                approval_token=tok_focus,
                approval_expires_at=exp,
            ),
        )
    assert focus_exc.value.status_code == 409
    assert focus_exc.value.code == DesktopControlErrorCode.FOCUS_CHANGED_ABORT
    assert svc.list_ledger("op:alice")[0].reason == DesktopControlErrorCode.FOCUS_CHANGED_ABORT.value

    # 6. Instant kill-switch revokes adapter immediately.
    svc.revoke("op:alice")
    assert adapter.available is False
    with pytest.raises(DesktopControlError) as rev_exc:
        await adapter.read_tree("com.example.notes")
    assert rev_exc.value.code == DesktopControlErrorCode.LANE_REVOKED

    svc.reset_lane("op:alice")
    assert adapter.available is True

    # 7. ContextVar operator binding isolates concurrent operators cleanly.
    alice = _make_operator("op:alice", "sess-alice")
    with bind_desktop_operator(alice):
        assert DaemonAccessibilityAdapter()._current_owner() is alice
    assert DaemonAccessibilityAdapter()._current_owner() is None


@pytest.mark.asyncio
async def test_phone_handoff_lifecycle_security_isolation_and_restart_persistence(
    tmp_path: Path,
    monkeypatch,
    fake_clock,
) -> None:
    monkeypatch.setattr("config.settings.settings.workspace_dir", str(tmp_path))
    alice = _make_operator("op:alice", "sess-alice", "ident-alice")
    bob = _make_operator("op:bob", "sess-bob", "ident-bob")

    closed_sessions: list[str] = []
    dedicated_browser_profile_service.set_hooks(
        session_launcher=lambda tag, _dir, _origins: f"sess-{tag[:6]}",
        session_closer=lambda sid: closed_sessions.append(sid),
    )

    dedicated_browser_profile_service.configure(
        alice.principal.principal_id,
        alice.session_id,
        profile_slug="work",
        allowed_origins=["https://accounts.example.com"],
        acknowledge_dedicated_only=True,
    )
    opened = dedicated_browser_profile_service.open_session(
        alice.principal.principal_id,
        alice.session_id,
    )
    assert opened["state"] == DedicatedBrowserProfileState.ACTIVE.value

    # Fail closed when no paired phone exists on the mesh.
    browser_phone_handoff_service.set_hooks(
        mesh_provider=lambda _owner: _phone_mesh_snapshot(paired=False),
    )
    with pytest.raises(BrowserPhoneHandoffError) as no_phone_exc:
        await browser_phone_handoff_service.create_handoff(
            alice,
            origin="https://accounts.example.com",
            reason=HandoffReason.TWO_FACTOR_AUTH,
        )
    assert no_phone_exc.value.code == "browser_handoff_phone_not_paired"

    # Wire paired phone mesh + capture dispatched payloads.
    dispatched: list[tuple[MeshNodeSummary, PhoneHandoffNotificationPayload]] = []

    def record_dispatch(
        phone: MeshNodeSummary,
        payload: PhoneHandoffNotificationPayload,
    ) -> str:
        dispatched.append((phone, payload))
        return f"notif-{len(dispatched)}"

    browser_phone_handoff_service.set_hooks(
        mesh_provider=lambda owner: _phone_mesh_snapshot(paired=(owner.principal.principal_id == "op:alice")),
        dispatcher=record_dispatch,
    )

    # Origin outside profile allowlist fails closed.
    with pytest.raises(BrowserPhoneHandoffError) as bad_origin_exc:
        await browser_phone_handoff_service.create_handoff(
            alice,
            origin="https://evil.example.org",
            reason=HandoffReason.TWO_FACTOR_AUTH,
        )
    assert bad_origin_exc.value.status_code == 403
    assert bad_origin_exc.value.code == "browser_handoff_origin_not_allowed"

    # Create 2FA handoff -> pauses dedicated profile, dispatches to paired phone, never solves/bypasses.
    digest = hashlib.sha256(b"totp-challenge-1").hexdigest()
    created = await browser_phone_handoff_service.create_handoff(
        alice,
        origin="https://accounts.example.com",
        reason=HandoffReason.TWO_FACTOR_AUTH,
        challenge_digest=digest,
        ttl_seconds=180,
    )
    handoff_id = created["handoff_id"]
    assert created["status"] == HandoffStatus.PENDING_OPERATOR.value
    assert created["auto_solve_attempted"] is False
    assert created["profile"]["paused_handoff_id"] == handoff_id
    assert len(dispatched) == 1
    assert dispatched[0][1].auto_solve_attempted is False
    assert dispatched[0][1].origin == "https://accounts.example.com"
    assert dispatched[0][1].challenge_digest == digest

    # Disk permissions are strictly 0600 on phone-handoffs.json.
    handoff_files = list((tmp_path / "browser-profiles").rglob("phone-handoffs.json"))
    assert len(handoff_files) == 1
    assert stat.S_IMODE(handoff_files[0].stat().st_mode) == 0o600

    # Opening/reconfiguring dedicated profile while paused fails closed.
    with pytest.raises(DedicatedProfileError) as paused_exc:
        dedicated_browser_profile_service.open_session(alice.principal.principal_id, alice.session_id)
    assert paused_exc.value.code == "browser_profile_paused_for_handoff"

    # Duplicate pending handoff fails closed.
    with pytest.raises(BrowserPhoneHandoffError) as dup_exc:
        await browser_phone_handoff_service.create_handoff(
            alice,
            origin="https://accounts.example.com",
            reason=HandoffReason.CAPTCHA_CHALLENGE,
        )
    assert dup_exc.value.code == "browser_handoff_already_pending"

    # Cross-operator isolation: Bob cannot see or resolve Alice's handoff.
    assert browser_phone_handoff_service.list_handoffs(bob) == []
    with pytest.raises(BrowserPhoneHandoffError) as cross_exc:
        browser_phone_handoff_service.resolve_handoff(
            bob,
            handoff_id,
            resolution=HandoffResolution.CLEARED,
            expected_challenge_digest=digest,
        )
    assert cross_exc.value.status_code == 404
    assert cross_exc.value.code == "browser_handoff_not_found"

    # Restart persistence: clear in-memory caches and reload from disk.
    dedicated_browser_profile_service._records.clear()
    browser_phone_handoff_service._records.clear()
    reloaded_list = browser_phone_handoff_service.list_handoffs(alice)
    assert len(reloaded_list) == 1
    assert reloaded_list[0]["handoff_id"] == handoff_id

    # Blind CLEARED without expected_challenge_digest fails closed with 422.
    with pytest.raises(BrowserPhoneHandoffError) as missing_digest_exc:
        browser_phone_handoff_service.resolve_handoff(
            alice,
            handoff_id,
            resolution=HandoffResolution.CLEARED,
        )
    assert missing_digest_exc.value.status_code == 422
    assert missing_digest_exc.value.code == "browser_handoff_digest_required"

    # Wrong expected_challenge_digest fails closed.
    with pytest.raises(BrowserPhoneHandoffError) as mismatch_exc:
        browser_phone_handoff_service.resolve_handoff(
            alice,
            handoff_id,
            resolution=HandoffResolution.CLEARED,
            expected_challenge_digest="0" * 64,
        )
    assert mismatch_exc.value.code == "browser_handoff_digest_mismatch"

    # Operator marks cleared -> resumes cleanly and consumes single-use handoff.
    resumed = browser_phone_handoff_service.resolve_handoff(
        alice,
        handoff_id,
        resolution=HandoffResolution.CLEARED,
        expected_challenge_digest=digest,
    )
    assert resumed["status"] == HandoffStatus.RESUMED.value
    assert resumed["resolution"] == HandoffResolution.CLEARED.value
    assert resumed["profile"]["paused_handoff_id"] is None

    # Replay fails closed.
    with pytest.raises(BrowserPhoneHandoffError) as replay_exc:
        browser_phone_handoff_service.resolve_handoff(
            alice,
            handoff_id,
            resolution=HandoffResolution.CLEARED,
            expected_challenge_digest=digest,
        )
    assert replay_exc.value.code == "browser_handoff_already_resolved"

    # Expiry fails closed.
    captcha = await browser_phone_handoff_service.create_handoff(
        alice,
        origin="https://accounts.example.com",
        reason=HandoffReason.CAPTCHA_CHALLENGE,
        ttl_seconds=60,
    )
    fake_clock.advance(65)
    with pytest.raises(BrowserPhoneHandoffError) as exp_exc:
        browser_phone_handoff_service.resolve_handoff(
            alice,
            captcha["handoff_id"],
            resolution=HandoffResolution.CLEARED,
            expected_challenge_digest=captcha["challenge_digest"],
        )
    assert exp_exc.value.code == "browser_handoff_expired"

    # Revoking dedicated profile cancels pending handoffs and blocks resolving fail-closed.
    login_handoff = await browser_phone_handoff_service.create_handoff(
        alice,
        origin="https://accounts.example.com",
        reason=HandoffReason.INTERACTIVE_LOGIN,
        ttl_seconds=120,
    )
    current_rev = dedicated_browser_profile_service.inspect(
        alice.principal.principal_id,
        alice.session_id,
    )["revision"]
    dedicated_browser_profile_service.revoke(
        alice.principal.principal_id,
        alice.session_id,
        expected_revision=current_rev,
    )
    with pytest.raises(BrowserPhoneHandoffError) as rev_exc:
        browser_phone_handoff_service.resolve_handoff(
            alice,
            login_handoff["handoff_id"],
            resolution=HandoffResolution.CLEARED,
            expected_challenge_digest=login_handoff["challenge_digest"],
        )
    assert rev_exc.value.code in {"browser_profile_revoked", "browser_handoff_already_resolved"}


@pytest.mark.asyncio
async def test_phone_handoff_api_endpoints_roundtrip(
    client,
    monkeypatch,
    tmp_path: Path,
    fake_clock,
) -> None:
    monkeypatch.setattr("config.settings.settings.workspace_dir", str(tmp_path))
    dedicated_browser_profile_service.set_hooks(
        session_launcher=lambda tag, _dir, _origins: f"sess-api-{tag[:6]}",
        session_closer=lambda _sid: None,
    )
    browser_phone_handoff_service.set_hooks(
        mesh_provider=lambda _owner: _phone_mesh_snapshot(paired=True),
    )

    cfg = await client.post(
        "/api/browser/dedicated-profile/configure",
        json={
            "profile_slug": "everyday",
            "allowed_origins": ["https://accounts.example.com"],
            "acknowledge_dedicated_only": True,
        },
    )
    assert cfg.status_code == 200, cfg.text
    opened = await client.post("/api/browser/dedicated-profile/session/open")
    assert opened.status_code == 200, opened.text

    create_resp = await client.post(
        "/api/browser/dedicated-profile/handoffs",
        json={
            "origin": "https://accounts.example.com",
            "reason": "two_factor_auth",
            "ttl_seconds": 180,
        },
    )
    assert create_resp.status_code == 200, create_resp.text
    assert create_resp.headers["cache-control"] == "no-store"
    created = create_resp.json()
    handoff_id = created["handoff_id"]
    assert created["status"] == "pending_operator"
    assert created["auto_solve_attempted"] is False

    list_resp = await client.get("/api/browser/dedicated-profile/handoffs")
    assert list_resp.status_code == 200, list_resp.text
    assert list_resp.headers["cache-control"] == "no-store"
    assert len(list_resp.json()["handoffs"]) == 1
    assert list_resp.json()["handoffs"][0]["handoff_id"] == handoff_id

    resolve_resp = await client.post(
        f"/api/browser/dedicated-profile/handoffs/{handoff_id}/resolve",
        json={
            "resolution": "cancelled",
            "expected_challenge_digest": created["challenge_digest"],
        },
    )
    assert resolve_resp.status_code == 200, resolve_resp.text
    assert resolve_resp.headers["cache-control"] == "no-store"
    assert resolve_resp.json()["status"] == "cancelled"
    assert resolve_resp.json()["profile"]["active_session_id"] is None
    assert resolve_resp.json()["profile"]["paused_handoff_id"] is None

    # Replay fails closed with 409.
    replay_resp = await client.post(
        f"/api/browser/dedicated-profile/handoffs/{handoff_id}/resolve",
        json={
            "resolution": "cleared",
            "expected_challenge_digest": created["challenge_digest"],
        },
    )
    assert replay_resp.status_code == 409
    assert replay_resp.json()["detail"]["code"] == "browser_handoff_already_resolved"

    # Honest default delivery reports queued_for_phone_poll (never fabricates a push notification ID).
    assert created["delivery_status"] == PhoneHandoffDeliveryStatus.QUEUED_FOR_PHONE_POLL.value
    assert created["notification_id"] is None

    # Invalid enum or unknown fields rejected with 422.
    bad_reason = await client.post(
        "/api/browser/dedicated-profile/handoffs",
        json={"origin": "https://accounts.example.com", "reason": "bypass_captcha"},
    )
    assert bad_reason.status_code == 422


@pytest.mark.asyncio
async def test_vault_create_once_race_and_reserved_prefix_blocking(
    async_db,
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr("config.settings.settings.workspace_dir", str(tmp_path))

    # Agent store_secret MUST refuse reserved desktop_control.* keys before touching vault.
    with pytest.raises(PermissionError, match="vault_reserved_system_key"):
        store_secret("desktop_control.approval_hmac_key", "attacker-chosen-key")
    with pytest.raises(PermissionError, match="vault_reserved_system_key"):
        store_secret("DESKTOP_CONTROL.other", "attacker-chosen-key")

    # Concurrent first-use initializations converge on the exact same 32-byte create-once key.
    s1, s2 = await asyncio.gather(
        load_or_create_vault_approval_secret(),
        load_or_create_vault_approval_secret(),
    )
    assert len(s1) == 32
    assert s1 == s2


@pytest.mark.asyncio
async def test_destructive_end_to_end_approval_flow_pending_projection_and_hash_only_mint(
    async_db,
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr("config.settings.settings.workspace_dir", str(tmp_path))
    now = get_clock().now(timezone.utc)
    # Seed real OperatorIdentity + OperatorSession so POST /api/approvals/{id}/approve runs end-to-end.
    principal_id = "operator:root:s6-alice-1"
    async with get_session() as db:
        identity = OperatorIdentity(id="ident-s6-1")
        op_session = OperatorSession(
            id="sess-s6-1",
            principal_id=principal_id,
            operator_identity_id=identity.id,
            token_hash="a" * 64,
            idle_expires_at=now + timedelta(hours=1),
            absolute_expires_at=now + timedelta(hours=8),
        )
        db.add(identity)
        db.add(op_session)

    operator = _make_operator(principal_id, "sess-s6-1", "ident-s6-1")
    unprivileged_operator = AuthenticatedOperator(
        principal=TrustPrincipal(
            principal_id="operator:root:s6-readonly-1",
            principal_type=PrincipalType.OPERATOR,
            session_id="sess-ro",
            operator_session_id="sess-ro",
            authenticated=True,
            revoked=False,
            grants=(),
        ),
        session_id="sess-ro",
        idle_expires_at=now + timedelta(hours=1),
        absolute_expires_at=now + timedelta(hours=8),
    )

    adapter = FakeAccessibilityAdapter({"com.example.notes": _sample_tree()})
    svc = DesktopControlService(
        ledger_path=tmp_path / "destr-e2e.sqlite3",
        secret_provider=load_or_create_vault_approval_secret,
        adapter=adapter,
    )
    preview_sha = hashlib.sha256(b"verified-destructive-preview").hexdigest()
    svc.register_screenshot_preview(principal_id, preview_sha)
    set_desktop_control_service(svc)

    current_op: list[AuthenticatedOperator] = [operator]
    app = FastAPI()

    @app.middleware("http")
    async def attach(request, call_next):
        request.state.operator = current_op[0]
        return await call_next(request)

    app.include_router(desktop_router, prefix="/api")
    app.include_router(approvals_router, prefix="/api")
    client = TestClient(app)

    try:
        # Missing CAPABILITY_EXECUTE fails closed with 401 on toggle/act, while revoke remains reachable.
        current_op[0] = unprivileged_operator
        assert client.post("/api/desktop-control/toggle", json={"enabled": True}).status_code == 401
        assert client.post("/api/desktop-control/revoke").status_code == 200
        current_op[0] = operator
        svc.reset_lane("operator:root:s6-readonly-1")

        assert client.post("/api/desktop-control/toggle", json={"enabled": True}).status_code == 200
        assert client.put(
            "/api/desktop-control/grants",
            json={"grants": [{"app_id": "com.example.notes", "allowed_actions": ["click", "type_text"]}]},
        ).status_code == 200

        # Unregistered screenshot preview digest fails closed for destructive action.
        unreg_resp = client.post(
            "/api/desktop-control/approvals/request",
            json={
                "app_id": "com.example.notes",
                "action_kind": "click",
                "element_id": "delete-account-btn",
                "idempotency_key": "destr-unreg-1",
                "destructive": True,
                "screenshot_preview_sha256": "f" * 64,
            },
        )
        assert unreg_resp.status_code == 403
        assert unreg_resp.json()["detail"]["code"] == DesktopControlErrorCode.SCREENSHOT_PREVIEW_REQUIRED.value

        # Destructive type_text with verified preview -> request -> GET /api/approvals/pending -> approve -> hash-only mint -> act.
        secret_text = "confirm-delete-secret-phrase"
        text_sha = hashlib.sha256(secret_text.encode("utf-8")).hexdigest()
        req_resp = client.post(
            "/api/desktop-control/approvals/request",
            json={
                "app_id": "com.example.notes",
                "action_kind": "type_text",
                "element_id": "delete-confirm-box",
                "text": secret_text,
                "idempotency_key": "destr-e2e-1",
                "destructive": True,
                "screenshot_preview_sha256": preview_sha,
            },
        )
        assert req_resp.status_code == 200, req_resp.text
        approval_id = req_resp.json()["approval_id"]

        # GET /api/approvals/pending projects safe desktop fields and NEVER leaks raw text.
        pending_resp = client.get(f"/api/approvals/pending?approval_id={approval_id}")
        assert pending_resp.status_code == 200, pending_resp.text
        pending_items = pending_resp.json()
        assert len(pending_items) == 1
        item = pending_items[0]
        assert item["app_id"] == "com.example.notes"
        assert item["action_kind"] == "type_text"
        assert item["element_id"] == "delete-confirm-box"
        assert item["text_sha256"] == text_sha
        assert item["destructive"] is True
        assert item["screenshot_preview_sha256"] == preview_sha
        assert secret_text not in str(item)

        # Operator approves via canonical POST /api/approvals/{approval_id}/approve.
        approve_resp = client.post(f"/api/approvals/{approval_id}/approve")
        assert approve_resp.status_code == 200, approve_resp.text
        assert approve_resp.json()["status"] == "approved"

        # Hash-only mint flow: caller supplies text_sha256 without resending plaintext text!
        mint_resp = client.post(
            "/api/desktop-control/approvals/mint",
            json={
                "approval_id": approval_id,
                "app_id": "com.example.notes",
                "action_kind": "type_text",
                "element_id": "delete-confirm-box",
                "text_sha256": text_sha,
                "idempotency_key": "destr-e2e-1",
                "destructive": True,
                "screenshot_preview_sha256": preview_sha,
            },
        )
        assert mint_resp.status_code == 200, mint_resp.text
        minted = mint_resp.json()

        act_resp = client.post(
            "/api/desktop-control/act",
            json={
                "app_id": "com.example.notes",
                "action_kind": "type_text",
                "element_id": "delete-confirm-box",
                "text": secret_text,
                "idempotency_key": "destr-e2e-1",
                "destructive": True,
                "screenshot_preview_sha256": preview_sha,
                "approval_token": minted["approval_token"],
                "approval_expires_at": minted["approval_expires_at"],
            },
        )
        assert act_resp.status_code == 200, act_resp.text
        assert act_resp.json()["status"] == "executed"
    finally:
        set_desktop_control_service(None)


@pytest.mark.asyncio
async def test_daemon_adapter_fail_closed_receipts_and_mesh_desktop_rpc(
    async_db,
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr("config.settings.settings.workspace_dir", str(tmp_path))
    next_resp: dict[str, Any] = {}

    async def fake_dispatcher(_node, _method, _params):
        return dict(next_resp)

    adapter = DaemonAccessibilityAdapter(
        mesh_provider=lambda: _desktop_mesh_snapshot(online=True, with_capability=True),
        dispatcher=fake_dispatcher,
    )
    req = DesktopActionRequest(
        app_id="com.example.notes",
        action_kind=DesktopActionKind.CLICK,
        element_id="save-1",
        idempotency_key="rcpt-1",
    )

    # Empty {} RPC payload fails closed with 502.
    next_resp.clear()
    with pytest.raises(DesktopControlError) as empty_exc:
        await adapter.perform_action_request(req)
    assert empty_exc.value.status_code == 502

    # Missing executed=True fails closed.
    next_resp.clear()
    next_resp.update(
        {
            "status": "ok",
            "result": {
                "app_id": "com.example.notes",
                "idempotency_key": "rcpt-1",
                "frontmost_app_verified": "com.example.notes",
            },
        }
    )
    with pytest.raises(DesktopControlError) as no_exec_exc:
        await adapter.perform_action_request(req)
    assert no_exec_exc.value.code == DesktopControlErrorCode.FOCUS_CHANGED_ABORT

    # Mismatched app_id fails closed.
    next_resp["result"] = {
        "executed": True,
        "app_id": "com.apple.Safari",
        "idempotency_key": "rcpt-1",
        "frontmost_app_verified": "com.example.notes",
    }
    with pytest.raises(DesktopControlError) as bad_app_exc:
        await adapter.perform_action_request(req)
    assert bad_app_exc.value.code == DesktopControlErrorCode.FOCUS_CHANGED_ABORT

    # Mismatched idempotency_key fails closed.
    next_resp["result"] = {
        "executed": True,
        "app_id": "com.example.notes",
        "idempotency_key": "wrong-key",
        "frontmost_app_verified": "com.example.notes",
    }
    with pytest.raises(DesktopControlError) as bad_key_exc:
        await adapter.perform_action_request(req)
    assert bad_key_exc.value.status_code == 502

    # Mismatched frontmost_app_verified fails closed.
    next_resp["result"] = {
        "executed": True,
        "app_id": "com.example.notes",
        "idempotency_key": "rcpt-1",
        "frontmost_app_verified": "com.apple.Terminal",
    }
    with pytest.raises(DesktopControlError) as bad_front_exc:
        await adapter.perform_action_request(req)
    assert bad_front_exc.value.code == DesktopControlErrorCode.FOCUS_CHANGED_ABORT

    # Non-boolean enabled ("false") in read_tree node fails closed with 502.
    next_resp.clear()
    next_resp.update(
        {
            "status": "ok",
            "result": {
                "app_id": "com.example.notes",
                "window_title": "Notes",
                "nodes": [{"element_id": "e1", "role": "button", "label": "X", "enabled": "false"}],
            },
        }
    )
    with pytest.raises(DesktopControlError) as bad_bool_exc:
        await adapter.read_tree("com.example.notes")
    assert bad_bool_exc.value.status_code == 502

    # Dedicated mesh dispatch_desktop_rpc_to_node works independently of mcp_manager.
    alice = _make_operator("op:alice", "sess-alice")
    monkeypatch.setattr(
        "src.nodes.mesh.build_device_mesh",
        lambda _owner, now=None: _desktop_mesh_snapshot(online=True, with_capability=True),
    )
    seen_mesh_calls: list[tuple[str, str]] = []

    async def fake_rpc_caller(node: MeshNodeSummary, method: str, params: dict[str, Any]) -> dict[str, Any]:
        seen_mesh_calls.append((node.node_id, method))
        return {
            "status": "ok",
            "result": {
                "app_id": params["app_id"],
                "window_title": "Via Mesh",
                "nodes": [],
            },
        }

    mesh_resp = await dispatch_desktop_rpc_to_node(
        alice,
        "mac-studio-1",
        method="desktop.read_tree",
        params={"app_id": "com.example.notes"},
        rpc_caller=fake_rpc_caller,
    )
    assert mesh_resp["status"] == "ok"
    assert seen_mesh_calls == [("mac-studio-1", "desktop.read_tree")]


def test_symlinked_wal_sidecar_and_symlinked_parent_refused_with_o_nofollow(tmp_path: Path) -> None:
    secret = b"s6-symlink-nofollow-secret-0123456789"
    victim = tmp_path / "victim.txt"
    victim.write_text("do-not-chmod", encoding="utf-8")
    victim.chmod(0o644)

    # 1. Symlinked parent directory must be refused without chmodding target.
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir(mode=0o755)
    real_dir.chmod(0o755)
    sym_dir = tmp_path / "sym_dir"
    sym_dir.symlink_to(real_dir)
    with pytest.raises(OSError):
        DesktopControlService(ledger_path=sym_dir / "ledger.sqlite3", approval_secret=secret)
    assert stat.S_IMODE(real_dir.stat().st_mode) == 0o755

    # 2. Symlinked -wal sidecar must be refused by O_NOFOLLOW without chmodding victim.
    ledger_dir = tmp_path / "clean_dir"
    ledger_path = ledger_dir / "ledger.sqlite3"
    svc = DesktopControlService(ledger_path=ledger_path, approval_secret=secret)
    wal_path = Path(f"{ledger_path}-wal")
    if wal_path.exists():
        wal_path.unlink()
    wal_path.symlink_to(victim)
    with pytest.raises(OSError):
        svc._tighten_file_modes()
    assert stat.S_IMODE(victim.stat().st_mode) == 0o644


@pytest.mark.asyncio
async def test_handoff_kill_switch_session_isolation_race_and_corrupt_storage(
    tmp_path: Path,
    monkeypatch,
    fake_clock,
) -> None:
    monkeypatch.setattr("config.settings.settings.workspace_dir", str(tmp_path))
    alice = _make_operator("op:alice", "sess-alice", "ident-alice")

    closed: list[str] = []
    launched_counter = [0]

    def fake_launcher(_tag: str, _dir: Path, _origins: tuple[str, ...]) -> str:
        launched_counter[0] += 1
        return f"sess-{launched_counter[0]}"

    dedicated_browser_profile_service.set_hooks(
        session_launcher=fake_launcher,
        session_closer=lambda sid: closed.append(sid),
    )
    browser_phone_handoff_service.set_hooks(
        mesh_provider=lambda _owner: _phone_mesh_snapshot(paired=True),
    )

    dedicated_browser_profile_service.configure(
        alice.principal.principal_id,
        alice.session_id,
        profile_slug="work",
        allowed_origins=["https://accounts.example.com"],
        acknowledge_dedicated_only=True,
    )
    s1 = dedicated_browser_profile_service.open_session(alice.principal.principal_id, alice.session_id)
    assert s1["active_session_id"] == "sess-1"

    h1 = await browser_phone_handoff_service.create_handoff(
        alice,
        origin="https://accounts.example.com",
        reason=HandoffReason.TWO_FACTOR_AUTH,
        ttl_seconds=120,
    )
    h1_id = h1["handoff_id"]

    # Kill switch closes S1 and cancels H1; reset + open S2 -> stale resume_from_handoff(H1) MUST NOT close S2!
    rev_now = dedicated_browser_profile_service.inspect(alice.principal.principal_id, alice.session_id)["revision"]
    killed = dedicated_browser_profile_service.activate_kill_switch(
        alice.principal.principal_id,
        alice.session_id,
        expected_revision=rev_now,
    )
    assert closed == ["sess-1"]
    assert browser_phone_handoff_service.list_handoffs(alice) == []

    reset = dedicated_browser_profile_service.reset_kill_switch(
        alice.principal.principal_id,
        alice.session_id,
        expected_revision=killed["revision"],
    )
    s2 = dedicated_browser_profile_service.open_session(alice.principal.principal_id, alice.session_id)
    assert s2["active_session_id"] == "sess-2"

    after_stale = dedicated_browser_profile_service.resume_from_handoff(
        alice.principal.principal_id,
        alice.session_id,
        handoff_id=h1_id,
        cancelled=True,
    )
    assert after_stale["active_session_id"] == "sess-2"
    assert closed == ["sess-1"]

    # Race test: create_handoff suspended during async dispatch while activate_kill_switch fires.
    dispatch_entered = asyncio.Event()
    dispatch_release = asyncio.Event()

    async def slow_dispatcher(_phone, _payload) -> str:
        dispatch_entered.set()
        await dispatch_release.wait()
        return "notif-raced"

    browser_phone_handoff_service.set_hooks(
        mesh_provider=lambda _owner: _phone_mesh_snapshot(paired=True),
        dispatcher=slow_dispatcher,
    )
    create_task = asyncio.create_task(
        browser_phone_handoff_service.create_handoff(
            alice,
            origin="https://accounts.example.com",
            reason=HandoffReason.CAPTCHA_CHALLENGE,
            ttl_seconds=120,
        )
    )
    await dispatch_entered.wait()
    cur_rev = dedicated_browser_profile_service.inspect(alice.principal.principal_id, alice.session_id)["revision"]
    dedicated_browser_profile_service.activate_kill_switch(
        alice.principal.principal_id,
        alice.session_id,
        expected_revision=cur_rev,
    )
    dispatch_release.set()
    with pytest.raises(BrowserPhoneHandoffError) as race_exc:
        await create_task
    assert race_exc.value.code == "browser_profile_kill_switch_active"
    assert browser_phone_handoff_service.list_handoffs(alice) == []

    # Corrupt phone-handoffs.json MUST fail closed with 500 (never silently return []).
    handoff_files = list((tmp_path / "browser-profiles").rglob("phone-handoffs.json"))
    assert handoff_files
    handoff_files[0].write_text("{corrupt-json", encoding="utf-8")
    browser_phone_handoff_service._records.clear()
    with pytest.raises(BrowserPhoneHandoffError) as corrupt_exc:
        browser_phone_handoff_service.list_handoffs(alice)
    assert corrupt_exc.value.status_code == 500
    assert corrupt_exc.value.code == "browser_handoff_storage_corrupt"


@pytest.mark.asyncio
async def test_destructive_preview_fails_closed_when_registry_is_empty(
    async_db,
    tmp_path: Path,
) -> None:
    """Fresh DesktopControlService with empty _registered_previews must refuse arbitrary 64-hex digests."""
    secret = b"s6-empty-preview-registry-secret-012345"
    adapter = FakeAccessibilityAdapter({"com.example.notes": _sample_tree()})
    svc = DesktopControlService(
        ledger_path=tmp_path / "empty-preview-registry.sqlite3",
        approval_secret=secret,
        adapter=adapter,
    )
    assert svc._registered_previews == {}
    svc.toggle("op:alice", enabled=True)
    svc.set_grants(
        "op:alice",
        [DesktopGrantScope(app_id="com.example.notes", allowed_actions=(DesktopActionKind.CLICK,))],
    )

    bogus_digest = "f" * 64
    with pytest.raises(DesktopControlError) as req_exc:
        await svc.request_approval(
            owner_principal_id="op:alice",
            operator_session_id="sess-alice",
            req=DesktopApprovalRequestPayload(
                app_id="com.example.notes",
                action_kind=DesktopActionKind.CLICK,
                element_id="delete-account-btn",
                idempotency_key="empty-reg-req-1",
                destructive=True,
                screenshot_preview_sha256=bogus_digest,
            ),
        )
    assert req_exc.value.status_code == 403
    assert req_exc.value.code == DesktopControlErrorCode.SCREENSHOT_PREVIEW_REQUIRED

    exp = int(get_clock().now(timezone.utc).timestamp()) + 120
    tok = compute_approval_token(
        secret=secret,
        owner_principal_id="op:alice",
        app_id="com.example.notes",
        action_kind=DesktopActionKind.CLICK,
        element_id="delete-account-btn",
        text="",
        idempotency_key="empty-reg-act-1",
        expires_at=exp,
        destructive=True,
        screenshot_preview_sha256=bogus_digest,
    )
    with pytest.raises(DesktopControlError) as act_exc:
        await svc.act(
            "op:alice",
            DesktopActionRequest(
                app_id="com.example.notes",
                action_kind=DesktopActionKind.CLICK,
                element_id="delete-account-btn",
                idempotency_key="empty-reg-act-1",
                approval_token=tok,
                approval_expires_at=exp,
                destructive=True,
                screenshot_preview_sha256=bogus_digest,
            ),
        )
    assert act_exc.value.status_code == 403
    assert act_exc.value.code == DesktopControlErrorCode.SCREENSHOT_PREVIEW_REQUIRED
    assert svc.list_ledger("op:alice") == ()


