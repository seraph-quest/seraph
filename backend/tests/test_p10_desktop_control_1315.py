"""Slice P10 tests: governed desktop accessibility control (#1315, fake tree only, zero OS input)."""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.desktop_control import router as desktop_router, set_desktop_control_service
from src.auth.service import AuthenticatedOperator
from src.desktop_control import (
    AccessibilityNode,
    AccessibilityTreeSnapshot,
    DesktopActionKind,
    DesktopActionRequest,
    DesktopControlError,
    DesktopControlErrorCode,
    DesktopControlService,
    DesktopGrantScope,
    DesktopLedgerStatus,
    FakeAccessibilityAdapter,
    InputLaneState,
    compute_approval_token,
)
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.utils.clock import get_clock

SECRET = b"p10-test-approval-secret-bytes-012345"


def _future_epoch(seconds: int = 300) -> int:
    return int(get_clock().now(timezone.utc).timestamp()) + seconds


def _make_operator(principal_id: str = "op-1", session_id: str = "sess-1") -> AuthenticatedOperator:
    now = datetime.now(timezone.utc)
    principal = TrustPrincipal(
        principal_id=principal_id,
        principal_type=PrincipalType.OPERATOR,
        session_id=session_id,
        operator_session_id=session_id,
        authenticated=True,
        revoked=False,
        grants=(AuthorityGrant.CAPABILITY_EXECUTE,),
    )
    return AuthenticatedOperator(
        principal=principal,
        session_id=session_id,
        idle_expires_at=now + timedelta(hours=1),
        absolute_expires_at=now + timedelta(hours=8),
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


def _token(
    *,
    owner: str = "op-1",
    app_id: str = "com.example.notes",
    action_kind: DesktopActionKind = DesktopActionKind.FOCUS,
    element_id: str = "editor-1",
    text: str = "",
    idempotency_key: str = "k-1",
    expires_at: int | None = None,
) -> tuple[str, int]:
    exp = _future_epoch() if expires_at is None else expires_at
    tok = compute_approval_token(
        secret=SECRET,
        owner_principal_id=owner,
        app_id=app_id,
        action_kind=action_kind,
        element_id=element_id,
        text=text,
        idempotency_key=idempotency_key,
        expires_at=exp,
    )
    return tok, exp


@pytest.mark.asyncio
async def test_scoped_grants_approval_binding_and_disk_hygiene(tmp_path: Path) -> None:
    ledger_dir = tmp_path / "secure"
    ledger_path = ledger_dir / "ledger.sqlite3"
    adapter = FakeAccessibilityAdapter({"com.example.notes": _sample_tree()})
    svc = DesktopControlService(
        ledger_path=ledger_path,
        approval_secret=SECRET,
        adapter=adapter,
    )

    # File permissions and WAL mode.
    assert stat.S_IMODE(ledger_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(ledger_path.stat().st_mode) == 0o600
    conn = sqlite3.connect(str(ledger_path))
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    finally:
        conn.close()

    # Default disabled -> fails closed.
    with pytest.raises(DesktopControlError) as exc:
        await svc.read_tree("op-1", "com.example.notes")
    assert exc.value.code == DesktopControlErrorCode.CONTROL_DISABLED

    # Enable without grants -> still fails closed.
    svc.toggle("op-1", enabled=True)
    with pytest.raises(DesktopControlError) as exc:
        await svc.read_tree("op-1", "com.example.notes")
    assert exc.value.code == DesktopControlErrorCode.GRANT_DENIED

    # Grant read_tree only -> read works, click denied.
    svc.set_grants(
        "op-1",
        [DesktopGrantScope(app_id="com.example.notes", allowed_actions=(DesktopActionKind.READ_TREE,))],
    )
    snap = await svc.read_tree("op-1", "com.example.notes")
    assert snap.window_title == "Scratch Note"
    with pytest.raises(DesktopControlError) as exc:
        await svc.act(
            "op-1",
            DesktopActionRequest(
                app_id="com.example.notes",
                action_kind=DesktopActionKind.CLICK,
                element_id="save-1",
                idempotency_key="click-denied-1",
            ),
        )
    assert exc.value.code == DesktopControlErrorCode.GRANT_DENIED

    # act() rejects READ_TREE with 422.
    with pytest.raises(DesktopControlError) as exc:
        await svc.act(
            "op-1",
            DesktopActionRequest(
                app_id="com.example.notes",
                action_kind=DesktopActionKind.READ_TREE,
                element_id="editor-1",
                idempotency_key="read-via-act",
            ),
        )
    assert exc.value.status_code == 422
    assert exc.value.code == DesktopControlErrorCode.ACTION_INVALID

    # Grant type_text -> requires exact single-use approval token + unexpired timestamp.
    svc.set_grants(
        "op-1",
        [DesktopGrantScope(app_id="com.example.notes", allowed_actions=(DesktopActionKind.TYPE_TEXT,))],
    )
    base_req = DesktopActionRequest(
        app_id="com.example.notes",
        action_kind=DesktopActionKind.TYPE_TEXT,
        element_id="editor-1",
        text="secret-text-value",
        idempotency_key="type-1",
    )
    with pytest.raises(DesktopControlError) as exc:
        await svc.act("op-1", base_req)
    assert exc.value.code == DesktopControlErrorCode.APPROVAL_REQUIRED

    expired_tok, expired_at = _token(
        action_kind=DesktopActionKind.TYPE_TEXT,
        element_id="editor-1",
        text="secret-text-value",
        idempotency_key="type-1",
        expires_at=_future_epoch(-10),
    )
    with pytest.raises(DesktopControlError) as exc:
        await svc.act(
            "op-1",
            base_req.model_copy(update={"approval_token": expired_tok, "approval_expires_at": expired_at}),
        )
    assert exc.value.code == DesktopControlErrorCode.APPROVAL_EXPIRED

    wrong_tok, exp = _token(
        action_kind=DesktopActionKind.TYPE_TEXT,
        element_id="editor-1",
        text="different-text",
        idempotency_key="type-1",
    )
    with pytest.raises(DesktopControlError) as exc:
        await svc.act(
            "op-1",
            base_req.model_copy(update={"approval_token": wrong_tok, "approval_expires_at": exp}),
        )
    assert exc.value.code == DesktopControlErrorCode.APPROVAL_MISMATCH

    # Delimiter-injection check: JSON canonical framing prevents cross-field collisions.
    fixed_exp = _future_epoch()
    tok_a = compute_approval_token(
        secret=SECRET,
        owner_principal_id="op-1",
        app_id="a\nb",
        action_kind=DesktopActionKind.TYPE_TEXT,
        element_id="c",
        text="x",
        idempotency_key="k",
        expires_at=fixed_exp,
    )
    tok_b = compute_approval_token(
        secret=SECRET,
        owner_principal_id="op-1",
        app_id="a",
        action_kind=DesktopActionKind.TYPE_TEXT,
        element_id="b\nc",
        text="x",
        idempotency_key="k",
        expires_at=fixed_exp,
    )
    assert tok_a != tok_b

    good_tok, good_exp = _token(
        action_kind=DesktopActionKind.TYPE_TEXT,
        element_id="editor-1",
        text="secret-text-value",
        idempotency_key="type-1",
    )
    entry = await svc.act(
        "op-1",
        base_req.model_copy(update={"approval_token": good_tok, "approval_expires_at": good_exp}),
    )
    assert entry.status == DesktopLedgerStatus.EXECUTED
    assert entry.text_sha256 == hashlib.sha256(b"secret-text-value").hexdigest()

    # Reusing the same approval token with a different idempotency_key fails closed.
    with pytest.raises(DesktopControlError) as exc:
        await svc.act(
            "op-1",
            base_req.model_copy(
                update={
                    "idempotency_key": "type-2",
                    "approval_token": good_tok,
                    "approval_expires_at": good_exp,
                }
            ),
        )
    assert exc.value.code == DesktopControlErrorCode.APPROVAL_MISMATCH

    # Verify raw SQLite bytes on disk NEVER contain the typed secret text.
    raw_bytes = ledger_path.read_bytes()
    assert b"secret-text-value" not in raw_bytes
    wal_path = Path(f"{ledger_path}-wal")
    if wal_path.exists():
        assert b"secret-text-value" not in wal_path.read_bytes()


@pytest.mark.asyncio
async def test_write_ahead_ledger_reopen_in_doubt_and_cancel(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.sqlite3"
    adapter = FakeAccessibilityAdapter({"com.example.notes": _sample_tree()})
    adapter.fail_next = RuntimeError("simulated_crash_mid_input")
    svc = DesktopControlService(
        ledger_path=ledger_path,
        approval_secret=SECRET,
        adapter=adapter,
    )
    svc.toggle("op-1", enabled=True)
    svc.set_grants(
        "op-1",
        [DesktopGrantScope(app_id="com.example.notes", allowed_actions=(DesktopActionKind.CLICK,))],
    )
    tok, exp = _token(
        action_kind=DesktopActionKind.CLICK,
        element_id="save-1",
        idempotency_key="crash-once-key",
    )
    req = DesktopActionRequest(
        app_id="com.example.notes",
        action_kind=DesktopActionKind.CLICK,
        element_id="save-1",
        idempotency_key="crash-once-key",
        approval_token=tok,
        approval_expires_at=exp,
    )
    with pytest.raises(RuntimeError, match="simulated_crash_mid_input"):
        await svc.act("op-1", req)

    # Reopen a brand new service instance on the same SQLite path: replay must still fail closed.
    reopened = DesktopControlService(
        ledger_path=ledger_path,
        approval_secret=SECRET,
        adapter=adapter,
    )
    reopened.toggle("op-1", enabled=True)
    reopened.set_grants(
        "op-1",
        [DesktopGrantScope(app_id="com.example.notes", allowed_actions=(DesktopActionKind.CLICK,))],
    )
    with pytest.raises(DesktopControlError) as exc:
        await reopened.act("op-1", req)
    assert exc.value.code == DesktopControlErrorCode.ACTION_ALREADY_RECORDED
    assert adapter.actions == []
    assert reopened.list_ledger("op-1")[0].status == DesktopLedgerStatus.FAILED

    # Simulate a hard-crash RECORDED row -> in_doubt_count increments and replay stays blocked.
    conn = sqlite3.connect(str(ledger_path))
    try:
        conn.execute(
            """
            INSERT INTO desktop_control_ledger (
                owner_principal_id, idempotency_key, app_id, action_kind,
                element_id, text_sha256, status, reason, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "op-1",
                "in-doubt-key",
                "com.example.notes",
                "click",
                "save-1",
                hashlib.sha256(b"").hexdigest(),
                "recorded",
                "",
                "2026-12-19T00:00:00+00:00",
                "2026-12-19T00:00:00+00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()
    assert reopened.status("op-1").in_doubt_count == 1
    in_doubt_tok, in_doubt_exp = _token(
        action_kind=DesktopActionKind.CLICK,
        element_id="save-1",
        idempotency_key="in-doubt-key",
    )
    with pytest.raises(DesktopControlError) as exc:
        await reopened.act(
            "op-1",
            req.model_copy(
                update={
                    "idempotency_key": "in-doubt-key",
                    "approval_token": in_doubt_tok,
                    "approval_expires_at": in_doubt_exp,
                }
            ),
        )
    assert exc.value.code == DesktopControlErrorCode.ACTION_ALREADY_RECORDED

    # Cancellation during adapter execution marks ledger row FAILED with reason='cancelled'.
    adapter.entered = asyncio.Event()
    adapter.gate = asyncio.Event()
    cancel_tok, cancel_exp = _token(
        action_kind=DesktopActionKind.CLICK,
        element_id="save-1",
        idempotency_key="cancel-key",
    )
    task = asyncio.create_task(
        reopened.act(
            "op-1",
            req.model_copy(
                update={
                    "idempotency_key": "cancel-key",
                    "approval_token": cancel_tok,
                    "approval_expires_at": cancel_exp,
                }
            ),
        )
    )
    await adapter.entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    entries = {e.idempotency_key: e for e in reopened.list_ledger("op-1")}
    assert entries["cancel-key"].status == DesktopLedgerStatus.FAILED
    assert entries["cancel-key"].reason == "cancelled"


@pytest.mark.asyncio
async def test_exclusive_lane_cross_operator_isolation_and_reset(tmp_path: Path) -> None:
    adapter = FakeAccessibilityAdapter({"com.example.notes": _sample_tree()})
    adapter.entered = asyncio.Event()
    adapter.gate = asyncio.Event()
    svc = DesktopControlService(
        ledger_path=tmp_path / "ledger.sqlite3",
        approval_secret=SECRET,
        adapter=adapter,
    )
    svc.toggle("op-1", enabled=True)
    svc.set_grants(
        "op-1",
        [DesktopGrantScope(app_id="com.example.notes", allowed_actions=(DesktopActionKind.FOCUS,))],
    )
    # Cross-operator isolation: op-2 cannot toggle or set grants while op-1 owns the lane.
    with pytest.raises(DesktopControlError) as exc:
        svc.toggle("op-2", enabled=True)
    assert exc.value.code == DesktopControlErrorCode.LANE_OWNER_MISMATCH
    with pytest.raises(DesktopControlError) as exc:
        svc.set_grants("op-2", [])
    assert exc.value.code == DesktopControlErrorCode.LANE_OWNER_MISMATCH

    tok1, exp1 = _token(idempotency_key="lane-1")
    tok2, exp2 = _token(idempotency_key="lane-2")
    req1 = DesktopActionRequest(
        app_id="com.example.notes",
        action_kind=DesktopActionKind.FOCUS,
        element_id="editor-1",
        idempotency_key="lane-1",
        approval_token=tok1,
        approval_expires_at=exp1,
    )
    req2 = req1.model_copy(
        update={"idempotency_key": "lane-2", "approval_token": tok2, "approval_expires_at": exp2}
    )

    t1 = asyncio.create_task(svc.act("op-1", req1))
    await adapter.entered.wait()
    assert svc.status("op-1").lane_state == InputLaneState.HELD
    assert svc.status("op-1").active_holder == "com.example.notes:focus"
    # Active holder is redacted for other operators.
    assert svc.status("op-2").active_holder is None

    # Queue second action behind the exclusive lane, wait one loop turn via loop.call_soon + Event.
    t2 = asyncio.create_task(svc.act("op-1", req2))
    queued = asyncio.Event()
    asyncio.get_running_loop().call_soon(queued.set)
    await queued.wait()

    # Emergency revoke while t1 holds the lane; toggle(enabled=True) must NOT clear REVOKED or HELD.
    svc.revoke("op-1")
    assert svc.status("op-1").lane_state == InputLaneState.REVOKED
    with pytest.raises(DesktopControlError) as exc:
        svc.toggle("op-1", enabled=True)
    assert exc.value.code == DesktopControlErrorCode.LANE_REVOKED
    with pytest.raises(DesktopControlError) as exc:
        svc.reset_lane("op-1")
    assert exc.value.code == DesktopControlErrorCode.LANE_BUSY

    adapter.gate.set()
    entry1 = await t1
    assert entry1.status == DesktopLedgerStatus.EXECUTED
    with pytest.raises(DesktopControlError) as exc:
        await t2
    assert exc.value.code == DesktopControlErrorCode.LANE_REVOKED
    assert svc.status("op-1").lane_state == InputLaneState.REVOKED
    assert len(adapter.actions) == 1

    # Other operator cannot steal _revoked_by by calling revoke() again, nor reset op-1's revoke.
    svc.revoke("op-2")
    with pytest.raises(DesktopControlError) as exc:
        svc.reset_lane("op-2")
    assert exc.value.code == DesktopControlErrorCode.LANE_OWNER_MISMATCH
    svc.reset_lane("op-1")
    assert svc.status("op-1").lane_state == InputLaneState.IDLE

    # Symlink leaf at ledger_path must be rejected by O_NOFOLLOW.
    symlink_target = tmp_path / "real_target.sqlite3"
    symlink_target.write_bytes(b"")
    symlink_path = tmp_path / "symlink_ledger.sqlite3"
    symlink_path.symlink_to(symlink_target)
    with pytest.raises(OSError):
        DesktopControlService(ledger_path=symlink_path, approval_secret=SECRET, adapter=adapter)

    # Toggle off while queued must NOT burn idempotency_key as BLOCKED_REVOKED.
    svc.toggle("op-1", enabled=True)
    svc.set_grants(
        "op-1",
        [DesktopGrantScope(app_id="com.example.notes", allowed_actions=(DesktopActionKind.FOCUS,))],
    )
    adapter.entered = asyncio.Event()
    adapter.gate = asyncio.Event()
    tok3, exp3 = _token(idempotency_key="lane-3")
    tok4, exp4 = _token(idempotency_key="lane-4")
    t3 = asyncio.create_task(
        svc.act("op-1", req1.model_copy(update={"idempotency_key": "lane-3", "approval_token": tok3, "approval_expires_at": exp3}))
    )
    await adapter.entered.wait()
    t4 = asyncio.create_task(
        svc.act("op-1", req1.model_copy(update={"idempotency_key": "lane-4", "approval_token": tok4, "approval_expires_at": exp4}))
    )
    q2 = asyncio.Event()
    asyncio.get_running_loop().call_soon(q2.set)
    await q2.wait()
    svc.toggle("op-1", enabled=False)
    assert svc.status("op-1").lane_state == InputLaneState.HELD
    adapter.gate.set()
    assert (await t3).status == DesktopLedgerStatus.EXECUTED
    with pytest.raises(DesktopControlError) as exc:
        await t4
    assert exc.value.code == DesktopControlErrorCode.CONTROL_DISABLED
    assert "lane-4" not in {e.idempotency_key for e in svc.list_ledger("op-1")}


def test_desktop_control_api_auth_validation_and_unconfigured_default(tmp_path: Path) -> None:
    # Default UnconfiguredDesktopAdapter fails closed with 503 and burns no ledger entry.
    unconfigured = DesktopControlService(ledger_path=tmp_path / "unconf.sqlite3", approval_secret=SECRET)
    set_desktop_control_service(unconfigured)
    try:
        app = FastAPI()

        @app.middleware("http")
        async def attach(request, call_next):
            request.state.operator = _make_operator()
            return await call_next(request)

        app.include_router(desktop_router, prefix="/api")
        client = TestClient(app)

        unauth = FastAPI()
        unauth.include_router(desktop_router, prefix="/api")
        assert TestClient(unauth).get("/api/desktop-control/status").status_code == 401

        st = client.get("/api/desktop-control/status")
        assert st.status_code == 200
        assert st.headers["cache-control"] == "no-store"
        assert st.json()["enabled"] is False
        assert st.json()["adapter_available"] is False

        client.post("/api/desktop-control/toggle", json={"enabled": True})
        client.put(
            "/api/desktop-control/grants",
            json={"grants": [{"app_id": "com.example.notes", "allowed_actions": ["click"]}]},
        )
        tok, exp = _token(action_kind=DesktopActionKind.CLICK, element_id="save-1", idempotency_key="u-1")
        act_503 = client.post(
            "/api/desktop-control/act",
            json={
                "app_id": "com.example.notes",
                "action_kind": "click",
                "element_id": "save-1",
                "idempotency_key": "u-1",
                "approval_token": tok,
                "approval_expires_at": exp,
            },
        )
        assert act_503.status_code == 503
        assert client.get("/api/desktop-control/ledger").json()["entries"] == []

        # Validation hardening: non-ASCII approval_token -> 422 (never 500), non-empty text on click -> 422,
        # duplicate app_id -> 422, invalid limit -> 422.
        non_ascii = client.post(
            "/api/desktop-control/act",
            json={
                "app_id": "com.example.notes",
                "action_kind": "click",
                "element_id": "save-1",
                "idempotency_key": "bad-tok",
                "approval_token": "é",
                "approval_expires_at": exp,
            },
        )
        assert non_ascii.status_code == 422

        click_text = client.post(
            "/api/desktop-control/act",
            json={
                "app_id": "com.example.notes",
                "action_kind": "click",
                "element_id": "save-1",
                "text": "nope",
                "idempotency_key": "bad-text",
            },
        )
        assert click_text.status_code == 422

        dup = client.put(
            "/api/desktop-control/grants",
            json={
                "grants": [
                    {"app_id": "com.example.notes", "allowed_actions": ["read_tree"]},
                    {"app_id": "com.example.notes", "allowed_actions": ["click"]},
                ]
            },
        )
        assert dup.status_code == 422
        assert client.get("/api/desktop-control/ledger?limit=0").status_code == 422
        assert client.get("/api/desktop-control/ledger?limit=999").status_code == 422
    finally:
        set_desktop_control_service(None)

    # Full lifecycle against FakeAccessibilityAdapter.
    svc = DesktopControlService(
        ledger_path=tmp_path / "ledger.sqlite3",
        approval_secret=SECRET,
        adapter=FakeAccessibilityAdapter({"com.example.notes": _sample_tree()}),
    )
    set_desktop_control_service(svc)
    try:
        app = FastAPI()

        @app.middleware("http")
        async def attach(request, call_next):
            request.state.operator = _make_operator()
            return await call_next(request)

        app.include_router(desktop_router, prefix="/api")
        client = TestClient(app)

        assert client.post("/api/desktop-control/toggle", json={"enabled": True}).json()["enabled"] is True
        assert client.put(
            "/api/desktop-control/grants",
            json={"grants": [{"app_id": "com.example.notes", "allowed_actions": ["read_tree", "click"]}]},
        ).status_code == 200
        tree_resp = client.post("/api/desktop-control/read-tree", json={"app_id": "com.example.notes"})
        assert tree_resp.status_code == 200
        assert tree_resp.headers["cache-control"] == "no-store"
        assert tree_resp.json()["window_title"] == "Scratch Note"

        tok, exp = _token(action_kind=DesktopActionKind.CLICK, element_id="save-1", idempotency_key="api-click-1")
        act_resp = client.post(
            "/api/desktop-control/act",
            json={
                "app_id": "com.example.notes",
                "action_kind": "click",
                "element_id": "save-1",
                "idempotency_key": "api-click-1",
                "approval_token": tok,
                "approval_expires_at": exp,
            },
        )
        assert act_resp.status_code == 200
        assert act_resp.json()["status"] == "executed"
        assert len(client.get("/api/desktop-control/ledger").json()["entries"]) == 1

        rev = client.post("/api/desktop-control/revoke")
        assert rev.status_code == 200
        assert rev.json()["lane_state"] == "revoked"
        assert rev.json()["grants"] == []

        reset = client.post("/api/desktop-control/reset")
        assert reset.status_code == 200
        assert reset.json()["lane_state"] == "idle"
    finally:
        set_desktop_control_service(None)
