"""#1316: Real interactive browser agency tests (sockets denied, zero real browser launches)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from src.approval.repository import (
    approval_decision_digest,
    approval_repository,
    fingerprint_tool_call,
)
from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.auth.service import test_bypass_operator as _test_bypass_operator
from src.browser.dedicated_profile import (
    BrowserApprovalActionKind,
    DedicatedBrowserProfileState,
    DedicatedProfileError,
    EXACT_APPROVAL_REQUIRED_ACTIONS,
    compute_browser_action_payload_digest,
    dedicated_browser_profile_service,
)
from src.browser.live_runtime import (
    InteractiveElement,
    LiveBrowserError,
    LiveBrowserErrorCode,
    LiveBrowserRuntime,
    _LaunchedPage,
    _LiveSessionEntry,
    _launch_dedicated_persistent_page,
    live_browser_runtime,
)
from src.nodes.mesh import (
    BROWSER_EDGE_RELAY_SERVER,
    DeviceMeshSnapshot,
    MeshDispatchAction,
    MeshDispatchResult,
    MeshDispatchStatus,
    MeshNodeKind,
    MeshNodeStatus,
    MeshNodeSummary,
    MeshPlatform,
    NodeCapability,
    NodeCapabilityKind,
    NodeCapabilityRiskTier,
    NodeCapabilityState,
)
from src.runtime_plugins.browser_seam import EXEMPT_ROUTES
from src.security.site_policy import evaluate_site_access
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.tools.approval import ApprovalRequired, ApprovalTool
from src.tools.audit import AuditedTool
from src.tools.browser_session_tool import browser_interact
from src.tools.browser_tool import _route_guarded_browser_request
from src.tools.secret_ref_tools import SecretRefResolvingTool
from tests.support.clock import fake_clock  # noqa: F401 - fixture
from tests.support.network import deny_sockets  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("deny_sockets")


class _FakeRoute:
    def __init__(self) -> None:
        self.aborted = False
        self.continued = False

    async def abort(self) -> None:
        self.aborted = True

    async def continue_(self) -> None:
        self.continued = True


class _FakeRequest:
    def __init__(self, url: str) -> None:
        self.url = url


class _FakePage:
    def __init__(self) -> None:
        self.url = "about:blank"
        self.closed = False
        self.handlers: dict[str, Any] = {}
        self.route_handler: Any = None
        self.close_error: Exception | None = None

    def on(self, event: str, handler: Any) -> None:
        self.handlers[event] = handler

    async def route(self, _pattern: str, handler: Any) -> None:
        self.route_handler = handler

    async def close(self) -> None:
        if self.close_error is not None:
            raise self.close_error
        self.closed = True


class _FakeContext:
    def __init__(self, page: _FakePage) -> None:
        self.pages = [page]
        self.closed = False
        self.handlers: dict[str, Any] = {}
        self.route_handler: Any = None
        self.close_error: Exception | None = None

    def on(self, event: str, handler: Any) -> None:
        self.handlers[event] = handler

    async def route(self, _pattern: str, handler: Any) -> None:
        self.route_handler = handler

    async def new_page(self) -> _FakePage:
        return self.pages[0]

    async def close(self) -> None:
        if self.close_error is not None:
            raise self.close_error
        self.closed = True


def _edge_mesh_snapshot(
    *,
    paired: bool = True,
    online: bool = True,
    with_browser_cap: bool = True,
    browser_cap_state: NodeCapabilityState | None = None,
    with_dsh_server: bool = True,
    revoked: bool = False,
) -> DeviceMeshSnapshot:
    nodes: list[MeshNodeSummary] = [
        MeshNodeSummary(
            node_id="core-host",
            label="Core",
            kind=MeshNodeKind.CORE_HOST,
            platform=MeshPlatform.LINUX,
            status=MeshNodeStatus.ONLINE,
            paired=True,
            revoked=False,
            can_dispatch=True,
            can_revoke=False,
            action_authority=True,
        )
    ]
    if paired:
        status = (
            MeshNodeStatus.REVOKED
            if revoked
            else (MeshNodeStatus.ONLINE if online else MeshNodeStatus.OFFLINE)
        )
        cap_state = (
            browser_cap_state
            if browser_cap_state is not None
            else (NodeCapabilityState.READY if (online and not revoked) else NodeCapabilityState.OFFLINE)
        )
        typed_caps = (
            (
                NodeCapability(
                    id="browser:edge",
                    kind=NodeCapabilityKind.BROWSER,
                    target_node_id="mac-edge-1",
                    display_name="Mac Edge Browser",
                    state=cap_state,
                    risk_tier=NodeCapabilityRiskTier.APPROVAL_REQUIRED,
                    tools=("browser_click",),
                ),
            )
            if with_browser_cap
            else ()
        )
        nodes.append(
            MeshNodeSummary(
                node_id="mac-edge-1",
                label="MacBook Pro",
                kind=MeshNodeKind.DESKTOP_DAEMON,
                platform=MeshPlatform.MACOS,
                status=status,
                paired=not revoked,
                revoked=revoked,
                can_dispatch=not revoked,
                can_revoke=not revoked,
                action_authority=online and not revoked and with_dsh_server,
                capabilities=("media.ingest",),
                mcp_servers=(BROWSER_EDGE_RELAY_SERVER,) if with_dsh_server else (),
                typed_capabilities=typed_caps,
                last_seen_at="2026-12-26T12:00:00Z",
            )
        )
    return DeviceMeshSnapshot(
        generated_at="2026-12-26T12:00:00Z",
        nodes=tuple(nodes),
        online_count=sum(1 for n in nodes if n.status is MeshNodeStatus.ONLINE),
        total_count=len(nodes),
    )


def test_persistent_profile_isolation_and_main_browser_rejection(tmp_path: Path, monkeypatch, fake_clock):
    monkeypatch.setattr("config.settings.settings.workspace_dir", str(tmp_path))

    for forbidden in (
        "~/.config/google-chrome/Default",
        "~/Library/Application Support/Google/Chrome",
        "~/.mozilla/firefox/default",
        "~/Library/Application Support/Firefox/Profiles/abc",
        "C:\\Users\\op\\AppData\\Local\\Microsoft\\Edge\\User Data",
        "~/Library/Application Support/BraveSoftware/Brave-Browser",
    ):
        with pytest.raises(DedicatedProfileError) as exc:
            dedicated_browser_profile_service.configure(
                "op:alice",
                "sess-1",
                profile_slug="isolated",
                allowed_origins=["https://example.com"],
                acknowledge_dedicated_only=True,
                profile_path_hint=forbidden,
            )
        assert exc.value.code == "browser_profile_path_refused"

    configured = dedicated_browser_profile_service.configure(
        "op:alice",
        "sess-1",
        profile_slug="isolated",
        allowed_origins=["https://example.com"],
        acknowledge_dedicated_only=True,
    )
    assert configured["cookie_import_blocked"] is True
    pdir = Path(configured["profile_dir"])
    pdir.relative_to(tmp_path / "browser-profiles")


@pytest.mark.asyncio
async def test_launch_dedicated_persistent_page_hardened_flags(tmp_path: Path, monkeypatch):
    captured: dict[str, Any] = {}
    fake_page = _FakePage()
    fake_context = _FakeContext(fake_page)

    class _FakeChromium:
        async def launch_persistent_context(self, **kwargs: Any) -> _FakeContext:
            captured.update(kwargs)
            return fake_context

    class _FakePlaywright:
        chromium = _FakeChromium()

        async def stop(self) -> None:
            captured["stopped"] = True

    class _FakeAsyncPlaywrightCM:
        async def start(self) -> _FakePlaywright:
            return _FakePlaywright()

    fake_mod = types.ModuleType("playwright.async_api")
    setattr(fake_mod, "async_playwright", lambda: _FakeAsyncPlaywrightCM())
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)

    profile_dir = tmp_path / "dedicated-chrome"
    profile_dir.mkdir()
    handle = await _launch_dedicated_persistent_page(profile_dir, executable_path="/opt/custom/chrome")
    try:
        assert handle.page is fake_page
        assert handle.context is fake_context
        assert handle.browser is None
        assert captured["user_data_dir"] == str(profile_dir)
        assert captured["headless"] is True
        assert captured["chromium_sandbox"] is True
        assert captured["accept_downloads"] is False
        assert captured["service_workers"] == "block"
        assert captured["permissions"] == []
        assert captured["executable_path"] == "/opt/custom/chrome"
    finally:
        await fake_context.close()
        await handle.playwright.stop()


@pytest.mark.asyncio
async def test_route_guard_enforces_allowed_origins_and_keeps_ssrf_checks(monkeypatch):
    # Ensure evaluate_site_access does not attempt DNS lookups under deny_sockets.
    monkeypatch.setattr(
        "src.security.site_policy._resolved_addresses",
        lambda host: ("93.184.216.34",) if host in {"example.com", "evil.example.net"} else (),
    )

    allowed_route = _FakeRoute()
    await _route_guarded_browser_request(
        allowed_route,
        _FakeRequest("https://example.com/app"),
        allowed_origins=("https://example.com",),
    )
    assert allowed_route.continued is True
    assert allowed_route.aborted is False

    outside_route = _FakeRoute()
    await _route_guarded_browser_request(
        outside_route,
        _FakeRequest("https://evil.example.net/exfil"),
        allowed_origins=("https://example.com",),
    )
    assert outside_route.aborted is True
    assert outside_route.continued is False

    empty_allowlist_route = _FakeRoute()
    await _route_guarded_browser_request(
        empty_allowlist_route,
        _FakeRequest("https://example.com/app"),
        allowed_origins=(),
    )
    assert empty_allowlist_route.aborted is True

    ssrf_route = _FakeRoute()
    await _route_guarded_browser_request(
        ssrf_route,
        _FakeRequest("http://127.0.0.1:8004/api/health"),
        allowed_origins=("http://127.0.0.1:8004",),
    )
    assert ssrf_route.aborted is True
    assert evaluate_site_access("http://127.0.0.1:8004/api/health").allowed is False


def test_dedicated_profile_uses_live_runtime_and_tracks_unclosed_on_close_error(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("config.settings.settings.workspace_dir", str(tmp_path))
    monkeypatch.setattr(
        "src.security.site_policy._resolved_addresses",
        lambda host: ("93.184.216.34",) if host == "example.com" else (),
    )
    created_contexts: list[_FakeContext] = []
    created_pages: list[_FakePage] = []

    async def fake_dedicated_factory(profile_dir: Path, *, executable_path: str | None = None) -> _LaunchedPage:
        del executable_path
        assert profile_dir.is_dir()
        page = _FakePage()
        ctx = _FakeContext(page)
        created_pages.append(page)
        created_contexts.append(ctx)
        return _LaunchedPage(page=page, context=ctx, browser=None, playwright=None)

    live_browser_runtime.set_dedicated_page_factory_for_tests(fake_dedicated_factory)
    try:
        # No custom hooks injected: dedicated_browser_profile_service delegates directly to live_browser_runtime.
        dedicated_browser_profile_service.configure(
            "op:alice",
            "sess-live",
            profile_slug="real-wired",
            allowed_origins=["https://example.com"],
            acknowledge_dedicated_only=True,
        )
        opened = dedicated_browser_profile_service.open_session("op:alice", "sess-live")
        sid = opened["active_session_id"]
        assert sid is not None
        assert live_browser_runtime.has_dedicated_session(sid) is True
        assert created_contexts[0].route_handler is not None

        # Simulate close failure on first kill-switch attempt -> propagates and records unclosed_session_id.
        created_contexts[0].close_error = RuntimeError("context close stalled")
        with pytest.raises(DedicatedProfileError) as exc:
            dedicated_browser_profile_service.activate_kill_switch(
                "op:alice",
                "sess-live",
                expected_revision=opened["revision"],
            )
        assert exc.value.code == "browser_profile_close_failed"
        assert live_browser_runtime.has_dedicated_session(sid) is True

        dedicated_browser_profile_service._records.clear()
        reloaded = dedicated_browser_profile_service.inspect("op:alice", "sess-live")
        assert reloaded["kill_switch_active"] is True
        assert reloaded["unclosed_session_id"] == sid

        # Clear injected fault and retry kill-switch -> actually closes the retained live handle.
        created_contexts[0].close_error = None
        retried = dedicated_browser_profile_service.activate_kill_switch(
            "op:alice",
            "sess-live",
            expected_revision=reloaded["revision"],
        )
        assert retried["unclosed_session_id"] is None
        assert created_contexts[0].closed is True
        assert created_pages[0].closed is True
        assert live_browser_runtime.has_dedicated_session(sid) is False
    finally:
        live_browser_runtime.set_dedicated_page_factory_for_tests(None)


def test_dedicated_runtime_open_rejects_symlink_and_empty_owner(tmp_path: Path):
    rt = LiveBrowserRuntime()
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real_dir)

    with pytest.raises(LiveBrowserError):
        rt.open_dedicated_session("", real_dir, ("https://example.com",))
    with pytest.raises(LiveBrowserError):
        rt.open_dedicated_session("owner-1", link, ("https://example.com",))


def test_compute_browser_action_payload_digest_deterministic_and_secret_free():
    secret = "super-sensitive-card-token-987654"
    d1 = compute_browser_action_payload_digest(
        origin="https://Example.COM:443/checkout?x=1",
        action_kind="PURCHASE",
        target="[data-seraph-ref=\"e4\"]",
        value=secret,
        session_id="bs-1",
        profile_id="sess-a",
    )
    d2 = compute_browser_action_payload_digest(
        origin="https://example.com",
        action_kind="purchase",
        target="[data-seraph-ref=\"e4\"]",
        value_sha256=hashlib.sha256(secret.encode("utf-8")).hexdigest(),
        session_id="bs-1",
        profile_id="sess-a",
    )
    assert len(d1) == 64
    assert d1 == d2
    assert secret not in d1
    d_diff = compute_browser_action_payload_digest(
        origin="https://example.com",
        action_kind="purchase",
        target="[data-seraph-ref=\"e5\"]",
        value=secret,
        session_id="bs-1",
        profile_id="sess-a",
    )
    assert d_diff != d1


@pytest.mark.asyncio
async def test_exact_payload_digest_enforced_for_sensitive_browser_actions(db):
    from src.browser.live_runtime import _LiveSessionEntry, _LaunchedPage

    owner_principal = TrustPrincipal(
        principal_id="op:alice",
        principal_type=PrincipalType.OPERATOR,
        authenticated=True,
        session_id="sess-browser-approval",
        operator_session_id="sess-browser-approval",
        grants=(AuthorityGrant.CAPABILITY_EXECUTE,),
    )
    tokens = set_runtime_context("sess-browser-approval", "balanced", trust_principal=owner_principal)
    try:
        submit_el = InteractiveElement(
            ref="e7",
            tag="button",
            role="button",
            input_type="submit",
            name="Pay now",
            text="Pay now",
            href="",
            is_submit=True,
            selector='[data-seraph-ref="e7"]',
        )
        # Seed a read-only element map on live_browser_runtime (zero Playwright/network).
        entry = _LiveSessionEntry(
            owner_session_id="sess-browser-approval",
            session_id="bs-pay",
            handle=_LaunchedPage(page=_FakePage()),
            current_url="https://shop.example.com/checkout",
            snapshot_url="https://shop.example.com/checkout",
            snapshot_revision="rev1234567890abc",
            ref_map={"e7": submit_el},
        )
        with live_browser_runtime._thread_lock:
            live_browser_runtime._sessions[("sess-browser-approval", "bs-pay")] = entry

        wrapped = ApprovalTool(browser_interact, is_mcp=False, risk_level_override="high")
        secret_value = "cc-secret-4242"

        # 1. Clicking an InteractiveElement with is_submit=True requires exact payload digest.
        # ApprovalTool.__call__ runs its own asyncio event loop, so execute it in a worker thread
        # (asyncio.to_thread preserves the current contextvars runtime context).
        def _invoke_submit_click() -> None:
            wrapped(
                action="click",
                session_id="bs-pay",
                ref="e7",
                expected_revision="rev1234567890abc",
                value=secret_value,
            )

        with pytest.raises(ApprovalRequired) as exc:
            await asyncio.to_thread(_invoke_submit_click)
        row = await approval_repository.get(exc.value.approval_id)
        assert row is not None
        details = json.loads(row.details_json or "{}")
        assert details["require_exact_payload_digest"] is True
        expected_digest = compute_browser_action_payload_digest(
            origin="https://shop.example.com/checkout",
            action_kind=BrowserApprovalActionKind.SUBMIT.value,
            target="e7",
            value=secret_value,
            session_id="bs-pay",
            profile_id="sess-browser-approval",
        )
        assert details["payload_digest"] == expected_digest
        # Raw value must never be stored in approval details_json!
        assert secret_value not in (row.details_json or "")

        # Missing digest fails closed.
        async with db() as session:
            with pytest.raises(ValueError, match="connector_send_payload_digest_required"):
                await approval_repository.resolve_exact_in_session(
                    session,
                    row.id,
                    "approved",
                    expected_digest=approval_decision_digest(row),
                    expected_payload_digest=None,
                )

        # Tampered digest fails closed.
        async with db() as session:
            with pytest.raises(ValueError, match="connector_send_payload_digest_mismatch"):
                await approval_repository.resolve_exact_in_session(
                    session,
                    row.id,
                    "approved",
                    expected_digest=approval_decision_digest(row),
                    expected_payload_digest="f" * 64,
                )

        # Exact digest succeeds.
        async with db() as session:
            resolved = await approval_repository.resolve_exact_in_session(
                session,
                row.id,
                "approved",
                expected_digest=approval_decision_digest(row),
                expected_payload_digest=expected_digest,
            )
            assert resolved is not None
            assert resolved.status == "approved"

        # 2. All EXACT_APPROVAL_REQUIRED_ACTIONS require exact payload digest.
        for action_kind in sorted(EXACT_APPROVAL_REQUIRED_ACTIONS):
            fp = fingerprint_tool_call("browser_interact", {"action": action_kind, "ref": "e1"})
            req = await approval_repository.get_or_create_pending(
                session_id="sess-browser-approval",
                tool_name="browser_interact",
                risk_level="high",
                summary=f"browser {action_kind}",
                fingerprint=fp,
                details={
                    "owner_principal_id": "op:alice",
                    "operator_session_id": "sess-browser-approval",
                    "require_exact_payload_digest": True,
                    "payload_digest": compute_browser_action_payload_digest(
                        origin="https://shop.example.com",
                        action_kind=action_kind,
                        target="e1",
                        value="",
                        session_id="bs-pay",
                        profile_id="sess-browser-approval",
                    ),
                },
            )
            req = await approval_repository.get(req.id)
            assert req is not None
            async with db() as session:
                with pytest.raises(ValueError, match="connector_send_payload_digest_required"):
                    await approval_repository.resolve_exact_in_session(
                        session,
                        req.id,
                        "approved",
                        expected_digest=approval_decision_digest(req),
                        expected_payload_digest=None,
                    )

        # 3. Non-submit browser_interact approval still resolves without expected_payload_digest.
        non_submit_fp = fingerprint_tool_call("browser_interact", {"action": "fill", "ref": "e2"})
        non_submit_req = await approval_repository.get_or_create_pending(
            session_id="sess-browser-approval",
            tool_name="browser_interact",
            risk_level="high",
            summary="browser fill",
            fingerprint=non_submit_fp,
            details={
                "owner_principal_id": "op:alice",
                "operator_session_id": "sess-browser-approval",
            },
        )
        non_submit_req = await approval_repository.get(non_submit_req.id)
        assert non_submit_req is not None
        async with db() as session:
            ok_row = await approval_repository.resolve_exact_in_session(
                session,
                non_submit_req.id,
                "approved",
                expected_digest=approval_decision_digest(non_submit_req),
                expected_payload_digest=None,
            )
            assert ok_row is not None
            assert ok_row.status == "approved"
    finally:
        with live_browser_runtime._thread_lock:
            live_browser_runtime._sessions.pop(("sess-browser-approval", "bs-pay"), None)
        reset_runtime_context(tokens)


@pytest.mark.asyncio
async def test_edge_relay_status_and_dispatch_fail_closed(client, monkeypatch, tmp_path: Path):
    monkeypatch.setattr("config.settings.settings.workspace_dir", str(tmp_path))
    assert ("GET", r"/api/browser/edge-relay") in EXEMPT_ROUTES

    # 1. No paired browser edge node -> available=False and dispatch fails closed with 503.
    with patch("src.nodes.mesh.build_device_mesh", return_value=_edge_mesh_snapshot(paired=False)):
        status_resp = await client.get("/api/browser/edge-relay")
        assert status_resp.status_code == 200
        assert status_resp.headers["cache-control"] == "no-store"
        body = status_resp.json()
        assert body["available"] is False
        assert body["blocked_reason"] == "no_paired_browser_edge_node"
        assert "site_policy.py" in body["site_policy_note"]

        dispatch_resp = await client.post(
            "/api/browser/edge-relay/dispatch",
            json={
                "node_id": "mac-edge-1",
                "tool_name": "browser_click",
                "confirmed": True,
            },
        )
        assert dispatch_resp.status_code == 503
        assert dispatch_resp.json()["detail"]["code"] == "no_paired_browser_edge_node"

    # 2. Paired node online WITH browser capability dispatches strictly via dispatch_to_mesh_node.
    mock_dispatch = AsyncMock(
        return_value=MeshDispatchResult(
            node_id="mac-edge-1",
            action=MeshDispatchAction.MCP_TOOL,
            status=MeshDispatchStatus.COMPLETED,
            checked_at="2026-12-26T12:00:00Z",
            node_status=MeshNodeStatus.ONLINE,
            tool_name="browser_click",
            server_name=BROWSER_EDGE_RELAY_SERVER,
            output="ok",
        )
    )
    with (
        patch("src.nodes.mesh.build_device_mesh", return_value=_edge_mesh_snapshot(paired=True, online=True)),
        patch("src.nodes.mesh.dispatch_to_mesh_node", mock_dispatch),
    ):
        status_ok = await client.get("/api/browser/edge-relay")
        assert status_ok.status_code == 200
        assert status_ok.json()["available"] is True
        assert status_ok.json()["paired_browser_nodes"][0]["has_dsh_browser_agent"] is True

        dispatch_ok = await client.post(
            "/api/browser/edge-relay/dispatch",
            json={
                "node_id": "mac-edge-1",
                "tool_name": "browser_click",
                "server_name": BROWSER_EDGE_RELAY_SERVER,
                "arguments": {"selector": "#ok"},
                "confirmed": True,
            },
        )
        assert dispatch_ok.status_code == 200
        assert dispatch_ok.json()["status"] == "completed"
        mock_dispatch.assert_awaited_once()
        call_kwargs = mock_dispatch.await_args.kwargs
        assert call_kwargs["action"] is MeshDispatchAction.MCP_TOOL
        assert call_kwargs["server_name"] == BROWSER_EDGE_RELAY_SERVER
        assert call_kwargs["tool_name"] == "browser_click"
        assert call_kwargs["confirmed"] is True

    # 3. Node without browser capability fails closed with 503/403.
    with patch(
        "src.nodes.mesh.build_device_mesh",
        return_value=_edge_mesh_snapshot(paired=True, online=True, with_browser_cap=False),
    ):
        resp_missing = await client.post(
            "/api/browser/edge-relay/dispatch",
            json={"node_id": "mac-edge-1", "tool_name": "browser_click", "confirmed": True},
        )
        assert resp_missing.status_code == 503

    # 4. Kill switch and revoke block dispatch with 409.
    op = _test_bypass_operator()
    cfg = dedicated_browser_profile_service.configure(
        op.principal.principal_id,
        op.session_id,
        profile_slug="edge-test",
        allowed_origins=["https://example.com"],
        acknowledge_dedicated_only=True,
    )
    killed = dedicated_browser_profile_service.activate_kill_switch(
        op.principal.principal_id,
        op.session_id,
        expected_revision=cfg["revision"],
    )
    with patch("src.nodes.mesh.build_device_mesh", return_value=_edge_mesh_snapshot(paired=True, online=True)):
        ks_status = await client.get("/api/browser/edge-relay")
        assert ks_status.json()["available"] is False
        assert ks_status.json()["blocked_reason"] == "browser_profile_kill_switch_active"
        ks_dispatch = await client.post(
            "/api/browser/edge-relay/dispatch",
            json={"node_id": "mac-edge-1", "tool_name": "browser_click", "confirmed": True},
        )
        assert ks_dispatch.status_code == 409
        assert ks_dispatch.json()["detail"]["code"] == "browser_profile_kill_switch_active"

    dedicated_browser_profile_service.revoke(
        op.principal.principal_id,
        op.session_id,
        expected_revision=killed["revision"],
    )
    with patch("src.nodes.mesh.build_device_mesh", return_value=_edge_mesh_snapshot(paired=True, online=True)):
        rev_status = await client.get("/api/browser/edge-relay")
        assert rev_status.json()["available"] is False
        assert rev_status.json()["blocked_reason"] == "browser_profile_revoked"
        rev_dispatch = await client.post(
            "/api/browser/edge-relay/dispatch",
            json={"node_id": "mac-edge-1", "tool_name": "browser_click", "confirmed": True},
        )
        assert rev_dispatch.status_code == 409
        assert rev_dispatch.json()["detail"]["code"] == "browser_profile_revoked"


@pytest.mark.asyncio
async def test_route_guard_rejects_userinfo_relative_ipv6_and_non_https(monkeypatch):
    monkeypatch.setattr(
        "src.security.site_policy._resolved_addresses",
        lambda _host: ("93.184.216.34",),
    )
    for bad_url in (
        "https://user:pass@example.com/checkout",
        "/relative/path",
        "http://example.com/app",
        "https://[2001:db8::1]/app",
    ):
        route = _FakeRoute()
        await _route_guarded_browser_request(
            route,
            _FakeRequest(bad_url),
            allowed_origins=("https://example.com",),
        )
        assert route.aborted is True, f"expected abort for {bad_url}"

    ipv6_route = _FakeRoute()
    await _route_guarded_browser_request(
        ipv6_route,
        _FakeRequest("https://[2606:2800:220:1:248:1893:25c8:1946]:8443/app"),
        allowed_origins=("https://[2606:2800:220:1:248:1893:25c8:1946]:8443",),
    )
    assert ipv6_route.continued is True

    ipv6_private_route = _FakeRoute()
    await _route_guarded_browser_request(
        ipv6_private_route,
        _FakeRequest("https://[2001:db8::1]:8443/app"),
        allowed_origins=("https://[2001:db8::1]:8443",),
    )
    assert ipv6_private_route.aborted is True


def test_dedicated_runtime_bounds_and_benign_already_closed_retry(tmp_path: Path):
    async def fake_factory(_dir: Path, *, executable_path: str | None = None) -> _LaunchedPage:
        del executable_path
        page = _FakePage()
        ctx = _FakeContext(page)
        return _LaunchedPage(page=page, context=ctx, browser=None, playwright=None)

    rt = LiveBrowserRuntime(dedicated_page_factory=fake_factory, max_sessions=2, max_sessions_per_owner=1)
    try:
        s1 = rt.open_dedicated_session("owner-a", tmp_path, ("https://example.com",))
        with pytest.raises(LiveBrowserError) as per_owner_exc:
            rt.open_dedicated_session("owner-a", tmp_path, ("https://example.com",))
        assert per_owner_exc.value.code is LiveBrowserErrorCode.SESSION_LIMIT

        s2 = rt.open_dedicated_session("owner-b", tmp_path, ("https://example.com",))
        with pytest.raises(LiveBrowserError) as total_exc:
            rt.open_dedicated_session("owner-c", tmp_path, ("https://example.com",))
        assert total_exc.value.code is LiveBrowserErrorCode.SESSION_LIMIT

        # Benign already-closed error clears the session without stranding unclosed_session_id.
        entry = rt._dedicated_sessions[s1]
        entry.handle.page.close_error = RuntimeError("Target page, context or browser has been closed")
        rt.close_dedicated_session(s1)
        assert rt.has_dedicated_session(s1) is False

        rt.close_dedicated_session(s2)
        assert rt.has_dedicated_session(s2) is False
    finally:
        rt.close_all()


def test_compute_browser_action_payload_digest_validates_value_sha256():
    with pytest.raises(ValueError, match="invalid_value_sha256"):
        compute_browser_action_payload_digest(
            origin="https://example.com",
            action_kind="submit",
            target="e1",
            value_sha256="not-a-hex-digest",
        )
    empty_ok = compute_browser_action_payload_digest(
        origin="https://example.com",
        action_kind="submit",
        target="e1",
        value="",
        value_sha256="",
    )
    assert len(empty_ok) == 64


@pytest.mark.asyncio
async def test_production_wrapper_stack_redacts_value_in_approval_and_pending_api(client, monkeypatch):
    from src.agent.session import session_manager
    from src.tools.browser_session_tool import _value_digest_fields

    op = _test_bypass_operator()
    session_obj = await session_manager.get_or_create(owner_principal_id=op.principal.principal_id)
    sid = session_obj.id
    principal = TrustPrincipal(
        principal_id=op.principal.principal_id,
        principal_type=PrincipalType.OPERATOR,
        authenticated=True,
        session_id=sid,
        operator_session_id=op.session_id,
        grants=(AuthorityGrant.CAPABILITY_EXECUTE,),
    )
    tokens = set_runtime_context(sid, "balanced", trust_principal=principal)
    try:
        submit_el = InteractiveElement(
            ref="e9",
            tag="button",
            role="button",
            input_type="submit",
            name="Confirm Purchase",
            text="Confirm Purchase",
            href="",
            is_submit=True,
            selector='[data-seraph-ref="e9"]',
        )
        entry = _LiveSessionEntry(
            owner_session_id=sid,
            session_id="bs-stack",
            handle=_LaunchedPage(page=_FakePage()),
            current_url="https://shop.example.com/confirm",
            snapshot_url="https://shop.example.com/confirm",
            snapshot_revision="rev9876543210abc",
            ref_map={"e9": submit_el},
        )
        with live_browser_runtime._thread_lock:
            live_browser_runtime._sessions[(sid, "bs-stack")] = entry

        stacked = ApprovalTool(
            AuditedTool(SecretRefResolvingTool(browser_interact)),
            is_mcp=False,
            risk_level_override="high",
        )
        raw_secret = "ultra-secret-cvv-9999"
        expected_val_sha, expected_val_bytes = _value_digest_fields(raw_secret)

        def _call_stacked() -> None:
            stacked(
                action="click",
                session_id="bs-stack",
                ref="e9",
                expected_revision="rev9876543210abc",
                value=raw_secret,
            )

        with pytest.raises(ApprovalRequired) as exc:
            await asyncio.to_thread(_call_stacked)
        approval_id = exc.value.approval_id

        # Check persisted approval row: raw secret absent, value_sha256 & value_bytes present.
        row = await approval_repository.get(approval_id)
        assert row is not None
        assert raw_secret not in (row.details_json or "")
        persisted = json.loads(row.details_json or "{}")
        assert persisted["arguments"]["value_sha256"] == expected_val_sha
        assert persisted["arguments"]["value_bytes"] == expected_val_bytes
        expected_digest = persisted["payload_digest"]

        # GET /api/approvals/pending exposes bounded non-secret preview fields.
        pending_resp = await client.get("/api/approvals/pending", params={"session_id": sid})
        assert pending_resp.status_code == 200
        pending_items = pending_resp.json()
        matched = next(item for item in pending_items if item["id"] == approval_id)
        assert matched["require_exact_payload_digest"] is True
        assert matched["payload_digest"] == expected_digest
        assert matched["origin"] == "https://shop.example.com"
        assert matched["action_kind"] == "submit"
        assert matched["target"] == "e9"
        assert matched["value_sha256"] == expected_val_sha
        assert matched["value_bytes"] == expected_val_bytes
        assert raw_secret not in json.dumps(matched)

        # POST /api/approvals/{id}/approve enforces missing, tampered, and valid payload_digest.
        missing_resp = await client.post(f"/api/approvals/{approval_id}/approve", json={})
        assert missing_resp.status_code == 409
        assert missing_resp.json()["detail"]["code"] == "connector_send_payload_digest_required"

        tampered_resp = await client.post(
            f"/api/approvals/{approval_id}/approve",
            json={"payload_digest": "0" * 64},
        )
        assert tampered_resp.status_code == 409
        assert tampered_resp.json()["detail"]["code"] == "connector_send_payload_digest_mismatch"

        ok_resp = await client.post(
            f"/api/approvals/{approval_id}/approve",
            json={"payload_digest": expected_digest},
        )
        assert ok_resp.status_code == 200
    finally:
        with live_browser_runtime._thread_lock:
            live_browser_runtime._sessions.pop((sid, "bs-stack"), None)
        reset_runtime_context(tokens)


@pytest.mark.asyncio
async def test_edge_relay_dispatch_strict_gating_ssrf_and_paused_handoff(client, monkeypatch, tmp_path: Path):
    monkeypatch.setattr("config.settings.settings.workspace_dir", str(tmp_path))
    monkeypatch.setattr(
        "src.security.site_policy._resolved_addresses",
        lambda host: ("93.184.216.34",) if host in {"example.com", "other.example.org"} else (),
    )

    op = _test_bypass_operator()
    dedicated_browser_profile_service.configure(
        op.principal.principal_id,
        op.session_id,
        profile_slug="edge-strict",
        allowed_origins=["https://example.com"],
        acknowledge_dedicated_only=True,
    )

    # 1. Online node with non-READY browser capability fails closed.
    with patch(
        "src.nodes.mesh.build_device_mesh",
        return_value=_edge_mesh_snapshot(
            paired=True,
            online=True,
            browser_cap_state=NodeCapabilityState.NEEDS_SETUP,
        ),
    ):
        st = await client.get("/api/browser/edge-relay")
        assert st.status_code == 200
        assert st.json()["available"] is False
        assert st.json()["blocked_reason"] == "browser_edge_node_capability_not_ready"
        dsp = await client.post(
            "/api/browser/edge-relay/dispatch",
            json={"node_id": "mac-edge-1", "tool_name": "browser_click", "confirmed": True},
        )
        assert dsp.status_code == 409
        assert dsp.json()["detail"]["code"] == "browser_edge_node_capability_not_ready"

    # 2. Offline node fails closed.
    with patch("src.nodes.mesh.build_device_mesh", return_value=_edge_mesh_snapshot(paired=True, online=False)):
        dsp = await client.post(
            "/api/browser/edge-relay/dispatch",
            json={"node_id": "mac-edge-1", "tool_name": "browser_click", "confirmed": True},
        )
        assert dsp.status_code == 409
        assert dsp.json()["detail"]["code"] == "browser_edge_node_offline"

    # 3. server_name override rejected with 422.
    override_resp = await client.post(
        "/api/browser/edge-relay/dispatch",
        json={
            "node_id": "mac-edge-1",
            "tool_name": "browser_click",
            "server_name": "evil-other-server",
            "confirmed": True,
        },
    )
    assert override_resp.status_code == 422

    # 4. SSRF / disallowed origin / non-http scheme URL arguments blocked.
    with patch("src.nodes.mesh.build_device_mesh", return_value=_edge_mesh_snapshot(paired=True, online=True)):
        for bad_args, expected_code in (
            ({"url": "http://127.0.0.1:8004/api/health"}, "browser_edge_relay_url_blocked"),
            ({"nested": {"href": "file:///etc/passwd"}}, "browser_edge_relay_url_blocked"),
            ({"target_origin": "https://other.example.org/steal"}, "browser_edge_relay_origin_not_allowed"),
        ):
            bad_resp = await client.post(
                "/api/browser/edge-relay/dispatch",
                json={
                    "node_id": "mac-edge-1",
                    "tool_name": "browser_navigate",
                    "arguments": bad_args,
                    "confirmed": True,
                },
            )
            assert bad_resp.status_code == 403, bad_resp.text
            assert bad_resp.json()["detail"]["code"] == expected_code

    # 5. Paused handoff blocks dispatch with 409.
    dedicated_browser_profile_service.pause_for_handoff(
        op.principal.principal_id,
        op.session_id,
        handoff_id="handoff-pause-1",
    )
    with patch("src.nodes.mesh.build_device_mesh", return_value=_edge_mesh_snapshot(paired=True, online=True)):
        paused_resp = await client.post(
            "/api/browser/edge-relay/dispatch",
            json={"node_id": "mac-edge-1", "tool_name": "browser_click", "confirmed": True},
        )
        assert paused_resp.status_code == 409
        assert paused_resp.json()["detail"]["code"] == "browser_profile_paused_for_handoff"
