"""Phase 3 tests (#1732): persistent live Playwright sessions and approval-gated browser_interact."""

from __future__ import annotations

import asyncio
import hashlib
import re
from typing import Any
from unittest.mock import patch

import pytest

from src.approval.exceptions import ApprovalRequired
from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.browser.live_runtime import (
    MAX_VALUE_BYTES,
    LiveBrowserError,
    LiveBrowserErrorCode,
    _LaunchedPage,
    live_browser_runtime,
    reset_live_browser_runtime,
)
from src.browser.sessions import browser_session_runtime
from src.runtime_plugins.browser_seam import _deactivate as deactivate_browser_seam, browser_seam
from src.runtime_plugins.capability_seams import SeamBlock
from src.runtime_plugins.ownership import BROWSER_DOMAIN
from src.security.site_policy import SiteAccessDecision
from src.tools.approval import ApprovalTool, wrap_tools_for_approval
from src.tools.audit import AuditedTool, _custom_audit_arguments
from src.tools.browser_session_tool import browser_interact, browser_session
from src.tools.policy import get_tool_approval_behavior, get_tool_metadata

_BLOCK = SeamBlock(BROWSER_DOMAIN, "Browser capability", "blocked", "capability_owner_blocked")


class _FakeLocator:
    def __init__(self, page: "_FakePage", selector: str) -> None:
        self._page = page
        self._selector = selector

    async def click(self, *, timeout: int = 0) -> None:
        self._page.actions.append(("click", self._selector, timeout))
        if self._page.redirect_on_click:
            self._page.url = self._page.redirect_on_click

    async def fill(self, value: str, *, timeout: int = 0) -> None:
        self._page.actions.append(("fill", self._selector, value, timeout))

    async def press_sequentially(self, value: str, *, timeout: int = 0) -> None:
        self._page.actions.append(("type", self._selector, value, timeout))

    async def press(self, key: str, *, timeout: int = 0) -> None:
        self._page.actions.append(("press", self._selector, key, timeout))

    async def select_option(self, *, value: str, timeout: int = 0) -> None:
        self._page.actions.append(("select", self._selector, value, timeout))

    async def wait_for(self, *, state: str = "visible", timeout: int = 0) -> None:
        self._page.actions.append(("wait_for", self._selector, state, timeout))

    async def scroll_into_view_if_needed(self, *, timeout: int = 0) -> None:
        self._page.actions.append(("scroll_into_view", self._selector, timeout))


class _FakePage:
    def __init__(self, url: str = "https://example.com/start") -> None:
        self.url = url
        self.title = "Example Page"
        self.scroll_y = 0
        self.closed = False
        self.actions: list[tuple[Any, ...]] = []
        self.route_handler: Any = None
        self.listeners: dict[str, Any] = {}
        self.redirect_on_click: str = ""
        self.elements: list[dict[str, Any]] = [
            {
                "tag": "input",
                "role": "textbox",
                "input_type": "text",
                "name": "query",
                "text": "",
                "href": "",
                "is_submit": False,
                "selector": "#query",
            },
            {
                "tag": "input",
                "role": "textbox",
                "input_type": "file",
                "name": "upload",
                "text": "",
                "href": "",
                "is_submit": False,
                "selector": "#upload",
            },
            {
                "tag": "select",
                "role": "combobox",
                "input_type": "",
                "name": "country",
                "text": "",
                "href": "",
                "is_submit": False,
                "selector": "#country",
            },
            {
                "tag": "button",
                "role": "button",
                "input_type": "submit",
                "name": "go",
                "text": "Submit",
                "href": "",
                "is_submit": True,
                "selector": "#submit-btn",
            },
        ]

    def on(self, event: str, handler: Any) -> None:
        self.listeners[event] = handler

    async def route(self, pattern: str, handler: Any) -> None:
        del pattern
        self.route_handler = handler

    async def goto(self, url: str, *, wait_until: str = "domcontentloaded", timeout: int = 0) -> Any:
        del wait_until, timeout
        self.url = url
        self.actions.append(("goto", url))
        return type("Resp", (), {"url": url})()

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        if "scrollBy" in script:
            self.scroll_y += int(arg or 0)
            self.actions.append(("scroll_by", int(arg or 0)))
            return None
        if "scrollTo(0, 0)" in script:
            self.scroll_y = 0
            return None
        if "scrollHeight" in script:
            self.scroll_y = 2000
            return None
        if "document.body ? document.body.innerText" in script:
            return "Hello interactive page"
        return {
            "url": self.url,
            "title": self.title,
            "scroll_y": self.scroll_y,
            "elements": list(self.elements),
        }

    async def content(self) -> str:
        return "<html><body>Hello</body></html>"

    async def screenshot(self, *, type: str = "png") -> bytes:
        del type
        return b"\x89PNG\r\n\x1a\n"

    async def wait_for_timeout(self, ms: int) -> None:
        self.actions.append(("wait_timeout", ms))

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self, selector)

    async def close(self) -> None:
        self.closed = True


class _FakeContext:
    def __init__(self) -> None:
        self.closed = False
        self.listeners: dict[str, Any] = {}
        self.route_handler: Any = None

    def on(self, event: str, handler: Any) -> None:
        self.listeners[event] = handler

    async def route(self, pattern: str, handler: Any) -> None:
        del pattern
        self.route_handler = handler

    async def close(self) -> None:
        self.closed = True


class _FakeBrowser:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def _extract_session_and_revision(output: str) -> tuple[str, str]:
    sid_match = re.search(r"session (bs-[0-9a-f]+)", output)
    rev_match = re.search(r"Revision: ([0-9a-f]+)\.", output)
    assert sid_match is not None, output
    assert rev_match is not None, output
    return sid_match.group(1), rev_match.group(1)


@pytest.fixture
def live_env(db, monkeypatch):
    del db
    pages: list[_FakePage] = []
    contexts: list[_FakeContext] = []
    browsers: list[_FakeBrowser] = []

    async def factory(_url: str) -> _LaunchedPage:
        page = _FakePage()
        ctx = _FakeContext()
        browser = _FakeBrowser()
        pages.append(page)
        contexts.append(ctx)
        browsers.append(browser)
        return _LaunchedPage(page=page, context=ctx, browser=browser)

    def _allow_example(url: str, *, resolve_dns: bool = True) -> SiteAccessDecision:
        del resolve_dns
        if "blocked.invalid" in url or "127.0.0.1" in url:
            return SiteAccessDecision(
                allowed=False,
                hostname="blocked.invalid",
                reason="internal_private" if "127.0.0.1" in url else "blocklisted_domain",
            )
        return SiteAccessDecision(allowed=True, hostname="example.com")

    browser_seam.phase = "unmanaged"
    browser_seam.block = None
    browser_session_runtime.reset_for_tests(delete_journal=True)
    live_browser_runtime.set_page_factory_for_tests(factory)
    monkeypatch.setattr("src.browser.live_runtime.evaluate_site_access", _allow_example)
    monkeypatch.setattr("src.tools.browser_tool.evaluate_site_access", _allow_example)
    from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal

    principal = TrustPrincipal(
        principal_id="operator:phase3",
        principal_type=PrincipalType.OPERATOR,
        grants=(AuthorityGrant.CAPABILITY_EXECUTE,),
        session_id="session-phase3",
    )
    tokens = set_runtime_context("session-phase3", "high_risk", trust_principal=principal)
    try:
        yield pages, contexts, browsers
    finally:
        reset_runtime_context(tokens)
        reset_live_browser_runtime()
        browser_session_runtime.reset_for_tests(delete_journal=True)
        browser_seam.phase = "unmanaged"
        browser_seam.block = None


def test_live_session_open_navigate_wait_scroll_interact_close(live_env):
    pages, contexts, browsers = live_env
    opened = browser_session(action="open", url="https://example.com/form", capture="interactive")
    assert "Opened browser session" in opened
    assert "[e1]" in opened
    assert "[e4] <button type=submit> role=button [submit]" in opened
    sid, rev = _extract_session_and_revision(opened)

    assert "live" in browser_session(action="list")

    nav = browser_session(action="navigate", session_id=sid, url="https://example.com/step2", capture="interactive")
    _, rev2 = _extract_session_and_revision(nav)
    assert rev2 != rev

    waited = browser_session(action="wait", session_id=sid, ref="e1", timeout_ms=250)
    assert "Waited in session" in waited
    scrolled = browser_session(action="scroll", session_id=sid, direction="down", amount=300)
    assert "Scroll Y: 300" in scrolled

    secret_text = "hunter2-super-secret"
    filled = browser_interact(
        action="fill",
        session_id=sid,
        ref="e1",
        expected_revision=rev2,
        value=secret_text,
    )
    assert "Executed fill on [e1]" in filled
    assert secret_text not in filled

    typed = browser_interact(
        action="type",
        session_id=sid,
        ref="e1",
        expected_revision=rev2,
        value="query-text",
        submit=True,
    )
    assert "Executed type on [e1]" in typed
    from config.settings import settings

    assert ("press", "#query", "Enter", int(settings.browser_timeout * 1000)) in pages[0].actions

    selected = browser_interact(
        action="select",
        session_id=sid,
        ref="e3",
        expected_revision=rev2,
        value="US",
    )
    assert "Executed select on [e3]" in selected

    clicked = browser_interact(
        action="click",
        session_id=sid,
        ref="e4",
        expected_revision=rev2,
    )
    assert "Executed click on [e4]" in clicked

    journal = browser_session_runtime.list_journal(owner_session_id="session-phase3", session_id=sid)
    serialized_journal = str(journal)
    assert secret_text not in serialized_journal
    expected_sha = hashlib.sha256(secret_text.encode("utf-8")).hexdigest()
    assert expected_sha in serialized_journal

    closed = browser_session(action="close", session_id=sid)
    assert closed == f"Closed browser session {sid}."
    assert pages[0].closed is True
    assert contexts[0].closed is True
    assert browsers[0].closed is True


def test_interact_rejects_stale_revision_url_drift_file_upload_and_large_value(live_env):
    pages, _, _ = live_env
    opened = browser_session(action="open", url="https://example.com/form", capture="interactive")
    sid, rev = _extract_session_and_revision(opened)

    stale = browser_interact(action="click", session_id=sid, ref="e4", expected_revision="0000000000000000")
    assert "Stale browser snapshot revision" in stale

    upload = browser_interact(action="fill", session_id=sid, ref="e2", expected_revision=rev, value="/etc/passwd")
    assert "File uploads" in upload

    upload_type = browser_interact(action="type", session_id=sid, ref="e2", expected_revision=rev, value="abc")
    assert "File uploads" in upload_type

    non_select = browser_interact(action="select", session_id=sid, ref="e1", expected_revision=rev, value="x")
    assert "<select>" in non_select

    too_big = browser_interact(
        action="fill",
        session_id=sid,
        ref="e1",
        expected_revision=rev,
        value="a" * (MAX_VALUE_BYTES + 1),
    )
    assert str(MAX_VALUE_BYTES) in too_big

    pages[0].url = "https://example.com/drifted"
    drifted = browser_interact(action="click", session_id=sid, ref="e4", expected_revision=rev)
    assert "Stale browser snapshot revision" in drifted


def test_site_policy_blocks_initial_url_subresource_route_and_post_click_redirect(live_env):
    pages, contexts, _ = live_env
    blocked = browser_session(action="open", url="https://blocked.invalid/secret", capture="interactive")
    assert "blocked by site policy" in blocked
    assert browser_session(action="list") == "No browser sessions are open."

    opened = browser_session(action="open", url="https://example.com/form", capture="interactive")
    sid, rev = _extract_session_and_revision(opened)

    aborted = []

    class _FakeRoute:
        async def abort(self):
            aborted.append("abort")

        async def continue_(self):
            aborted.append("continue")

    class _FakeReq:
        def __init__(self, url: str):
            self.url = url

    asyncio.run(contexts[0].route_handler(_FakeRoute(), _FakeReq("http://127.0.0.1:8080/internal")))
    assert aborted == ["abort"]
    assert pages[0].route_handler is None

    # Popup guard ignores main page itself.
    contexts[0].listeners["page"](pages[0])
    assert pages[0].closed is False

    pages[0].redirect_on_click = "http://127.0.0.1:8080/admin"
    redirect_err = browser_interact(action="click", session_id=sid, ref="e4", expected_revision=rev)
    assert "internal/private" in redirect_err
    assert pages[0].url == "about:blank"
    stale_after = browser_interact(action="click", session_id=sid, ref="e4", expected_revision=rev)
    assert "Stale browser snapshot revision" in stale_after


def test_browser_seam_blocks_live_actions_and_deactivate_closes_sessions(live_env):
    pages, contexts, browsers = live_env
    opened = browser_session(action="open", url="https://example.com/form", capture="interactive")
    sid, rev = _extract_session_and_revision(opened)

    browser_seam.phase = "attached"
    browser_seam.block = _BLOCK

    assert "browser capability is unavailable" in browser_session(
        action="open", url="https://example.com/2", capture="interactive"
    )
    assert "browser capability is unavailable" in browser_session(
        action="navigate", session_id=sid, url="https://example.com/2"
    )
    assert "browser capability is unavailable" in browser_session(
        action="snapshot", session_id=sid, capture="interactive"
    )
    assert "browser capability is unavailable" in browser_session(
        action="wait", session_id=sid, timeout_ms=100
    )
    assert "browser capability is unavailable" in browser_session(
        action="scroll", session_id=sid, direction="down"
    )
    assert "browser capability is unavailable" in browser_interact(
        action="click", session_id=sid, ref="e4", expected_revision=rev
    )
    assert sid in browser_session(action="list")
    assert "URL:" in browser_session(action="read", session_id=sid)

    asyncio.run(deactivate_browser_seam())
    assert pages[0].closed is True
    assert contexts[0].closed is True
    assert browsers[0].closed is True
    assert browser_session(action="close", session_id=sid) == f"Closed browser session {sid}."


def test_browser_interact_approval_wrapping_secret_refs_and_audit_redaction(live_env):
    metadata = get_tool_metadata("browser_interact")
    assert metadata is not None
    assert metadata["policy_modes"] == ["balanced", "full"]
    assert get_tool_approval_behavior("browser_interact") == "always"
    assert getattr(browser_interact, "accepts_secret_refs", False) is False

    wrapped = wrap_tools_for_approval([browser_interact])[0]
    assert isinstance(wrapped, ApprovalTool)

    with pytest.raises(ApprovalRequired):
        wrapped(
            action="fill",
            session_id="bs-missing",
            ref="e1",
            expected_revision="abc",
            value="super-secret",
        )

    audited = AuditedTool(browser_interact)
    assert isinstance(audited, AuditedTool)
    redacted_args = _custom_audit_arguments(
        browser_interact,
        {
            "action": "fill",
            "session_id": "bs-1",
            "ref": "e1",
            "expected_revision": "abc",
            "value": "super-secret",
        },
    )
    assert redacted_args is not None
    assert "value" not in redacted_args
    assert redacted_args["value_sha256"] == hashlib.sha256(b"super-secret").hexdigest()
    assert redacted_args["value_bytes"] == len(b"super-secret")


def test_missing_chromium_binary_raises_typed_error():
    from src.browser.live_runtime import _default_playwright_page_factory

    class _FakeChromium:
        async def launch(self, **_kwargs):
            raise RuntimeError("Executable doesn't exist at /ms-playwright/chromium")

    class _FakePW:
        chromium = _FakeChromium()

        async def stop(self):
            return None

    class _FakeCM:
        async def start(self):
            return _FakePW()

    with patch("playwright.async_api.async_playwright", return_value=_FakeCM()):
        with pytest.raises(LiveBrowserError) as exc_info:
            asyncio.run(_default_playwright_page_factory("https://example.com"))
    assert exc_info.value.code == LiveBrowserErrorCode.CHROMIUM_UNAVAILABLE


def test_snapshot_js_and_href_redaction_and_file_click_and_quarantine_and_errors(live_env):
    from src.browser.live_runtime import _INTERACTIVE_SNAPSHOT_JS, _format_interactive_content, InteractiveElement

    assert "el.value" not in _INTERACTIVE_SNAPSHOT_JS
    assert "removeAttribute('data-seraph-ref')" in _INTERACTIVE_SNAPSHOT_JS
    assert "data-seraph-ref" in _INTERACTIVE_SNAPSHOT_JS

    formatted = _format_interactive_content(
        url="https://example.com/a?token=secret",
        title="Test",
        revision="deadbeefdeadbeef",
        scroll_y=0,
        elements=(
            InteractiveElement(
                ref="e1",
                tag="a",
                role="link",
                input_type="",
                name="",
                text="",
                href="https://user:pass@example.com/p?token=secret",
                is_submit=False,
                selector='[data-seraph-ref="e1"]',
            ),
        ),
    )
    assert "pass" not in formatted
    assert "secret" not in formatted

    opened = browser_session(action="open", url="https://example.com/form", capture="interactive")
    sid, rev = _extract_session_and_revision(opened)

    # CLICK on input[type=file] is blocked.
    file_click = browser_interact(action="click", session_id=sid, ref="e2", expected_revision=rev)
    assert "File uploads" in file_click

    # Cross-owner isolation.
    other_tokens = set_runtime_context("other-owner", "high_risk")
    try:
        assert "not found" in browser_interact(action="click", session_id=sid, ref="e4", expected_revision=rev)
        assert "not found" in browser_session(action="navigate", session_id=sid, url="https://example.com/2")
    finally:
        reset_runtime_context(other_tokens)

    # Quarantined session fails closed before executing live actions.
    browser_session_runtime.control_session(
        sid,
        owner_session_id="session-phase3",
        action="quarantine",
        reason="operator_hold",
    )
    assert "quarantined" in browser_session(action="navigate", session_id=sid, url="https://example.com/2")
    assert "quarantined" in browser_session(action="snapshot", session_id=sid, capture="interactive")
    assert "quarantined" in browser_session(action="wait", session_id=sid, timeout_ms=50)
    assert "quarantined" in browser_session(action="scroll", session_id=sid, direction="down")
    assert "quarantined" in browser_interact(action="click", session_id=sid, ref="e4", expected_revision=rev)

    # Unquarantine and verify raw Playwright exception is translated and redacted.
    browser_session_runtime.control_session(
        sid,
        owner_session_id="session-phase3",
        action="recover",
        reason="resume",
    )
    pages, _, _ = live_env

    async def _boom_click(**_kwargs):
        raise RuntimeError("sensitive-token-leak-xyz")

    orig_locator = pages[0].locator

    def _boom_locator(sel: str):
        loc = orig_locator(sel)
        loc.click = _boom_click  # type: ignore[method-assign]
        return loc

    pages[0].locator = _boom_locator  # type: ignore[method-assign]
    err = browser_interact(action="click", session_id=sid, ref="e4", expected_revision=rev)
    assert "Interactive browser click failed" in err
    assert "sensitive-token-leak-xyz" not in err
