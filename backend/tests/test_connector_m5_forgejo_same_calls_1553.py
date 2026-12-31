"""M5 (#1585): the Forgejo provider wrapper and the direct owner path make the same
fake-transport calls for both the read (provision -> preview) and write
(prepare -> approve -> execute) journeys.

Cordis-independent: ``forgejo_provider`` delegates directly to
``forgejo.forgejo_service.native`` (``prepare`` / ``approve`` / ``execute``),
so no Cordis child is required and this test never carries ``needs_cordis``.
Every provider HTTP contact runs through the real ``request_pinned_https`` and
``ForgejoTitleBrowser`` runtime backed by an in-process ``httpx.MockTransport``
(zero real network, zero Chromium process, zero inference, zero evals).

The read journey provisions one connection and compares two separately-admitted
``preview`` jobs (distinct ``request_key``s to avoid idempotent-ledger
collision) over the consistent identity / issue / timeline triple.

The write journey provisions one connection, runs the full
``prepare -> approve -> execute`` issue-title edit through the direct owner
path and again through ``forgejo_provider`` (explicitly exercising
``forgejo_provider.approve`` as well as ``prepare`` and ``execute``), and
asserts exact transport-call equality with a non-empty guard.
"""
from __future__ import annotations

import html
import json
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, quote_plus
import uuid

from fastapi import FastAPI
import httpx
import pytest

from config.settings import settings
from src.api import auth, forgejo, goals
from src.api.forgejo import ForgejoOwner
from src.auth.middleware import OperatorAuthMiddleware
from src.browser import task_runner
from src.browser.forgejo_issue_title import ORIGIN, digest
from src.browser.forgejo_profile import ForgejoTitleBrowser
from src.connectors.forgejo_provider import forgejo_provider
from src.db.models import Goal, OperatorSession
from src.integrations.forgejo_controls import ForgejoService
from src.vault.repository import vault_repository
from tests.test_inference_accounting import accounting_db  # noqa: F401

pytestmark = [pytest.mark.asyncio]

_USER_NAME = "seraph_fixture925"
_USER_ID = 7
_REPOSITORY = "fixture925"
_REPOSITORY_ID = 5
_ISSUE_ID = 19
_ISSUE_INDEX = 1
_PASSWORD = "local-fixture-password"
_INITIAL_TITLE = "Initial issue summary"
_UPDATED_TITLE = "Updated issue summary"
_UPDATED_AT = "2026-10-04T04:00:00Z"
_AUTH_SECRET = "forgejo-same-calls-auth-secret"
_BOOTSTRAP_PATH = Path(__file__).parent / "fixtures" / "forgejo_signed_bootstrap_v15.json"


def _signed_issue_document() -> bytes:
    """Build an issue HTML document matching the pinned signed v15 bootstrap."""
    scripts = json.loads(_BOOTSTRAP_PATH.read_text(encoding="utf-8"))["scripts"]
    script_tags = "".join(
        "<script"
        + "".join(
            f' {name}="{html.escape(value, quote=True)}"'
            for name, value in entry["attributes"].items()
        )
        + ">"
        + entry["text"]
        + "</script>"
        for entry in scripts
    )
    return f"<!doctype html><html><head>{script_tags}</head><body></body></html>".encode("utf-8")


def _encode_title_form(title: str) -> bytes:
    return ("title=" + quote_plus(title, safe="*").replace("~", "%7E")).encode("ascii")


def _path_with_query(url: httpx.URL) -> str:
    return url.path + (f"?{url.query.decode()}" if url.query else "")


class _FakeForgejoProvider:
    """In-process Forgejo v15.0.9 HTTP fixture behind ``httpx.MockTransport``."""

    def __init__(self, *, initial_title: str = _INITIAL_TITLE) -> None:
        self.calls: list[tuple[str, str]] = []
        self.document_bytes = _signed_issue_document()
        self.initial_title = initial_title
        self.current_title = initial_title
        self.timeline: list[dict[str, object]] = []
        self._session_counter = 0
        self.transport = httpx.MockTransport(self._handle)

    def reset_issue(self) -> None:
        self.current_title = self.initial_title
        self.timeline = []

    def _new_session_value(self) -> str:
        self._session_counter += 1
        return f"sessiontoken{self._session_counter:020d}"

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        assert request.url.scheme == "https"
        assert request.headers.get("host") == "codeberg.org"
        assert request.extensions.get("sni_hostname") in ("codeberg.org", b"codeberg.org")

        path_query = _path_with_query(request.url)
        self.calls.append((request.method, path_query))

        if request.method == "GET" and request.url.path == "/api/v1/user":
            assert request.headers.get("authorization", "").startswith("Basic ")
            return httpx.Response(200, json={"id": _USER_ID, "login": _USER_NAME})

        if request.method == "GET" and request.url.path == "/user/login":
            return httpx.Response(200, content=b"<html><body>login</body></html>")

        if request.method == "POST" and request.url.path == "/user/login":
            body = parse_qs((await request.aread()).decode("utf-8"))
            assert body.get("user_name") == [_USER_NAME]
            assert body.get("password") == [_PASSWORD]
            cookie = (
                f"session={self._new_session_value()}; Path=/; Secure; HttpOnly; SameSite=Lax"
            )
            return httpx.Response(302, headers={"location": "/", "set-cookie": cookie})

        issue_api_path = f"/api/v1/repos/{_USER_NAME}/{_REPOSITORY}/issues/{_ISSUE_INDEX}"
        issue_page_path = f"/{_USER_NAME}/{_REPOSITORY}/issues/{_ISSUE_INDEX}"

        if request.method == "GET" and request.url.path == issue_api_path:
            return httpx.Response(
                200,
                json={
                    "id": _ISSUE_ID,
                    "number": _ISSUE_INDEX,
                    "title": self.current_title,
                    "updated_at": _UPDATED_AT,
                    "repository": {
                        "id": _REPOSITORY_ID,
                        "full_name": f"{_USER_NAME}/{_REPOSITORY}",
                    },
                },
            )

        if request.method == "GET" and request.url.path == f"{issue_api_path}/timeline":
            return httpx.Response(
                200,
                headers={"x-total-count": str(len(self.timeline))},
                json=self.timeline,
            )

        if request.method == "GET" and request.url.path == issue_page_path:
            return httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                content=self.document_bytes,
            )

        if request.method == "POST" and request.url.path == f"{issue_page_path}/title":
            parsed = parse_qs((await request.aread()).decode("utf-8"))
            new_title = parsed["title"][0]
            old_title = self.current_title
            self.current_title = new_title
            self.timeline.append(
                {
                    "id": 100 + len(self.timeline),
                    "type": "change_title",
                    "old_title": old_title,
                    "new_title": new_title,
                    "user": {"id": _USER_ID},
                }
            )
            return httpx.Response(200, json={"title": new_title})

        raise AssertionError(f"unexpected Forgejo fixture request: {request.method} {path_query}")


class _FakeRoute:
    def __init__(self) -> None:
        self.status: int | None = None
        self.headers: dict[str, str] = {}
        self.body: bytes = b""
        self.aborted = False

    async def fulfill(self, *, status: int, headers: dict[str, str], body: bytes) -> None:
        self.status = status
        self.headers = dict(headers)
        self.body = body

    async def abort(self) -> None:
        self.aborted = True


class _FakeRequest:
    def __init__(
        self,
        *,
        url: str,
        method: str,
        resource_type: str,
        frame: SimpleNamespace,
        headers: dict[str, str],
        post_data_buffer: bytes | None = None,
    ) -> None:
        self.url = url
        self.method = method
        self.resource_type = resource_type
        self.frame = frame
        self.redirected_from = None
        self.post_data_buffer = post_data_buffer
        self._headers = dict(headers)

    async def all_headers(self) -> dict[str, str]:
        return dict(self._headers)


class _NavigationContext:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _FakeLocator:
    def __init__(self, page: "_FakePage", selector: str) -> None:
        self._page = page
        self._selector = selector

    async def wait_for(self, *, timeout: int = 0) -> None:
        del timeout

    async def count(self) -> int:
        if self._selector in {
            ".repository.view.issue",
            "#issue-title-editor input",
            "#issue-title-edit-show",
        }:
            return 1
        return 0

    async def get_attribute(self, name: str) -> str | None:
        if self._selector == "#issue-title-editor input":
            if name == "maxlength":
                return "245"
            if name == "data-old-title":
                return self._page.old_title
        if self._selector == "#issue-title-editor .primary.button" and name == "data-update-url":
            return f"{self._page.page_path}/title"
        return None

    async def input_value(self) -> str:
        assert self._selector == "#issue-title-editor input"
        return self._page.current_title

    async def all_text_contents(self) -> list[str]:
        assert self._selector == "details.dropdown .header strong"
        return [self._page.provider_login]

    async def fill(self, value: str) -> None:
        assert self._selector == "#issue-title-editor input"
        self._page.pending_title = value

    async def click(self) -> None:
        if self._selector == "#issue-title-edit-show":
            return
        if self._selector == "#issue-title-editor .primary.button":
            await self._page.submit_title()
            return
        raise AssertionError(f"unexpected click selector: {self._selector}")


class _FakePage:
    def __init__(self, *, page_path: str, old_title: str, provider_login: str) -> None:
        self.page_path = page_path
        self.old_title = old_title
        self.current_title = old_title
        self.pending_title = old_title
        self.provider_login = provider_login
        self.url = ""
        self.main_frame = SimpleNamespace(url="")
        self._route_handler = None
        self._last_html = b""
        self._closed = False

    def is_closed(self) -> bool:
        return self._closed

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self, selector)

    def expect_navigation(self, *, wait_until: str = "domcontentloaded", timeout: int = 0) -> _NavigationContext:
        del wait_until, timeout
        return _NavigationContext()

    async def goto(self, url: str, *, wait_until: str = "domcontentloaded", timeout: int = 0) -> None:
        del wait_until, timeout
        assert self._route_handler is not None
        self.url = url
        self.main_frame.url = url
        route = _FakeRoute()
        request = _FakeRequest(
            url=url,
            method="GET",
            resource_type="document",
            frame=self.main_frame,
            headers={"sec-fetch-site": "none"},
        )
        await self._route_handler(route, request)
        assert not route.aborted and route.status == 200
        self._last_html = route.body

    async def submit_title(self) -> None:
        assert self._route_handler is not None
        route = _FakeRoute()
        request = _FakeRequest(
            url=f"{self.url}/title",
            method="POST",
            resource_type="fetch",
            frame=self.main_frame,
            headers={
                "origin": ORIGIN,
                "sec-fetch-site": "same-origin",
                "referer": self.url,
                "content-type": "application/x-www-form-urlencoded;charset=UTF-8",
            },
            post_data_buffer=_encode_title_form(self.pending_title),
        )
        await self._route_handler(route, request)
        assert not route.aborted and route.status == 200
        self.current_title = self.pending_title
        await self.goto(self.url)

    async def content(self) -> str:
        return self._last_html.decode("utf-8")


class _FakeContext:
    def __init__(self, *, page_path: str, old_title: str, provider_login: str) -> None:
        self._page = _FakePage(
            page_path=page_path,
            old_title=old_title,
            provider_login=provider_login,
        )
        self._listeners: dict[str, list[object]] = {}
        self.closed = False

    async def new_page(self) -> _FakePage:
        return self._page

    async def route(self, pattern: str, handler: object) -> None:
        assert pattern == "**/*"
        self._page._route_handler = handler

    def on(self, event_name: str, handler: object) -> None:
        self._listeners.setdefault(event_name, []).append(handler)

    async def cookies(self) -> list[object]:
        return []

    async def close(self) -> None:
        self._page._closed = True
        self.closed = True


class _FakeBrowser:
    def __init__(self, *, page_path: str, old_title: str, provider_login: str) -> None:
        self._page_path = page_path
        self._old_title = old_title
        self._provider_login = provider_login
        self.contexts: list[_FakeContext] = []
        self.closed = False

    async def new_context(self, **_options: object) -> _FakeContext:
        ctx = _FakeContext(
            page_path=self._page_path,
            old_title=self._old_title,
            provider_login=self._provider_login,
        )
        self.contexts.append(ctx)
        return ctx

    async def close(self) -> None:
        self.closed = True


def _install_fake_browser_launch(
    monkeypatch: pytest.MonkeyPatch,
    *,
    page_path: str,
    old_title: str,
    provider_login: str,
) -> list[_FakeBrowser]:
    browsers: list[_FakeBrowser] = []

    async def fake_launch_session(
        self: task_runner.BrowserTaskRunner,
        resources: task_runner._BrowserLaunchResources,
        *,
        chromium_sandbox: bool = False,
    ) -> task_runner._BrowserSession:
        del self
        assert chromium_sandbox is True
        resources.launch_attempted = True
        browser = _FakeBrowser(
            page_path=page_path,
            old_title=old_title,
            provider_login=provider_login,
        )
        browsers.append(browser)
        initial_context = await browser.new_context()
        resources.browser = browser
        resources.context = initial_context
        resources.session = task_runner._BrowserSession(browser=browser, context=initial_context)
        return resources.session

    monkeypatch.setattr(task_runner.BrowserTaskRunner, "_launch_session", fake_launch_session)
    return browsers


async def _bootstrap_provisioned_forgejo(accounting_db, monkeypatch: pytest.MonkeyPatch):
    root, _db_engine, factory = accounting_db
    os.chmod(root, 0o700)
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_secret", _AUTH_SECRET)
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test,localhost,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", "http://localhost:3001")
    monkeypatch.setattr(settings, "operator_auth_cookie_secure", False)
    auth._reset_login_throttle_for_tests()

    fixture = _FakeForgejoProvider(initial_title=_INITIAL_TITLE)
    service = ForgejoService(
        browser=ForgejoTitleBrowser(
            local_transport=fixture.transport,
            resolver=lambda _host, _port: ["1.1.1.1"],
        )
    )
    monkeypatch.setattr(forgejo, "forgejo_service", service)

    app = FastAPI()
    app.add_middleware(OperatorAuthMiddleware)
    app.include_router(auth.router, prefix="/api/auth")
    app.include_router(goals.router, prefix="/api")
    app.include_router(forgejo.router, prefix="/api")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": "http://localhost:3001"},
    ) as client:
        login = await client.post("/api/auth/login", json={"password": _AUTH_SECRET})
        assert login.status_code == 200, login.text

        goal_resp = await client.post("/api/goals", json={"title": "Forgejo same-calls"})
        assert goal_resp.status_code == 200, goal_resp.text
        goal = goal_resp.json()

        async with factory.accounting_sessions() as db:
            goal_row = await db.get(Goal, goal["id"])
            assert goal_row is not None
            session_row = await db.get(OperatorSession, goal_row.owner_session_id)
            assert session_row is not None
            owner = ForgejoOwner(
                principal_id=goal_row.owner_principal_id,
                session_id=goal_row.owner_session_id,
                authenticated_token_hash=session_row.token_hash,
            )

        await vault_repository.store(
            "forgejo-same-calls-input",
            json.dumps({"user_name": _USER_NAME, "password": _PASSWORD}),
            owner_principal_id=owner.principal_id,
        )
        configured = await client.put(
            "/api/capabilities/forgejo/connection",
            json={"vault_key": "forgejo-same-calls-input", "expected_revision": 0},
        )
        assert configured.status_code == 200, configured.text
        consent = await client.put(
            "/api/capabilities/forgejo/connection/read-consent",
            json={"expected_revision": 1, "read_ack": True},
        )
        assert consent.status_code == 200, consent.text

    # Provision the session once via the owner path so preview and title jobs share
    # the same active connection and numeric identity.
    provision_job = await service.native.prepare(
        owner,
        operation="provision",
        fields={},
        request_key=str(uuid.uuid4()),
        goal_id=goal["id"],
        goal_revision=goal["revision"],
        expected_revision=1,
    )
    provisioned = await service.native.execute(
        owner,
        provision_job["job_id"],
        expected_revision=provision_job["revision"],
        fencing_token=provision_job["lease"]["fencing_token"],
    )
    assert provisioned["status"] == "succeeded"
    assert fixture.calls == [
        ("GET", "/api/v1/user"),
        ("GET", "/user/login"),
        ("POST", "/user/login"),
        ("GET", "/api/v1/user"),
    ]
    fixture.calls.clear()
    return service, fixture, owner, goal


async def test_forgejo_read_journey_wrapper_and_direct_make_the_same_fake_transport_calls(
    accounting_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, fixture, owner, goal = await _bootstrap_provisioned_forgejo(accounting_db, monkeypatch)
    preview_fields = {
        "owner": _USER_NAME,
        "repository": _REPOSITORY,
        "issue_index": _ISSUE_INDEX,
        "new_title": _UPDATED_TITLE,
    }
    common = {
        "operation": "preview",
        "fields": preview_fields,
        "goal_id": goal["id"],
        "goal_revision": goal["revision"],
        "expected_revision": 1,
    }

    # Direct path: owner service.native.prepare -> execute (distinct request_key).
    fixture.calls.clear()
    direct_job = await service.native.prepare(owner, request_key=str(uuid.uuid4()), **common)
    direct_done = await service.native.execute(
        owner,
        direct_job["job_id"],
        expected_revision=direct_job["revision"],
        fencing_token=direct_job["lease"]["fencing_token"],
    )
    direct_calls = list(fixture.calls)
    direct_output = await service.native.output(owner, direct_done["job_id"])

    # Wrapper path: forgejo_provider.prepare -> execute (distinct request_key).
    fixture.calls.clear()
    wrapper_job = await forgejo_provider.prepare(owner, request_key=str(uuid.uuid4()), **common)
    wrapper_done = await forgejo_provider.execute(
        owner,
        wrapper_job["job_id"],
        expected_revision=wrapper_job["revision"],
        fencing_token=wrapper_job["lease"]["fencing_token"],
    )
    wrapper_calls = list(fixture.calls)
    wrapper_output = await service.native.output(owner, wrapper_done["job_id"])

    issue_api_path = f"/api/v1/repos/{_USER_NAME}/{_REPOSITORY}/issues/{_ISSUE_INDEX}"
    assert direct_job["job_id"] != wrapper_job["job_id"]
    assert direct_done["status"] == "succeeded" and wrapper_done["status"] == "succeeded"
    assert direct_done["no_learning"] is True and wrapper_done["no_learning"] is True
    assert wrapper_calls, "the wrapper preview produced no Forgejo transport calls"
    assert wrapper_calls == direct_calls == [
        ("GET", "/api/v1/user"),
        ("GET", issue_api_path),
        ("GET", f"{issue_api_path}/timeline?page=1&limit=21"),
    ]
    assert {k: v for k, v in wrapper_output.items() if k != "job_id"} == {
        k: v for k, v in direct_output.items() if k != "job_id"
    }


async def test_forgejo_write_journey_wrapper_and_direct_make_the_same_fake_transport_calls(
    accounting_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, fixture, owner, goal = await _bootstrap_provisioned_forgejo(accounting_db, monkeypatch)
    page_path = f"/{_USER_NAME}/{_REPOSITORY}/issues/{_ISSUE_INDEX}"
    launched_browsers = _install_fake_browser_launch(
        monkeypatch,
        page_path=page_path,
        old_title=_INITIAL_TITLE,
        provider_login=_USER_NAME,
    )
    preview_fields = {
        "owner": _USER_NAME,
        "repository": _REPOSITORY,
        "issue_index": _ISSUE_INDEX,
        "new_title": _UPDATED_TITLE,
    }

    async def prepare_preview():
        job = await service.native.prepare(
            owner,
            operation="preview",
            fields=preview_fields,
            request_key=str(uuid.uuid4()),
            goal_id=goal["id"],
            goal_revision=goal["revision"],
            expected_revision=1,
        )
        done = await service.native.execute(
            owner,
            job["job_id"],
            expected_revision=job["revision"],
            fencing_token=job["lease"]["fencing_token"],
        )
        assert done["status"] == "succeeded"
        return done, await service.native.output(owner, done["job_id"])

    # Direct path: prepare -> approve -> execute through service.native.
    direct_preview, direct_preview_output = await prepare_preview()
    fixture.calls.clear()
    direct_job = await service.native.prepare(
        owner,
        operation="title",
        fields={},
        request_key=str(uuid.uuid4()),
        goal_id=goal["id"],
        goal_revision=goal["revision"],
        expected_revision=1,
        preview_job_id=direct_preview["job_id"],
        preview_digest=digest(direct_preview_output),
    )
    direct_approved = await service.native.approve(
        owner,
        direct_job["job_id"],
        approval_id=direct_job["approval"]["id"],
        decision="approved",
        exact_ack=True,
    )
    assert direct_approved["approval"]["status"] == "approved"
    direct_done = await service.native.execute(
        owner,
        direct_approved["job_id"],
        expected_revision=direct_approved["revision"],
        fencing_token=direct_approved["lease"]["fencing_token"],
    )
    direct_calls = list(fixture.calls)
    direct_output = await service.native.output(owner, direct_done["job_id"])

    # Reset the fake provider issue state so the wrapper write starts from the
    # identical pre-edit issue title and empty timeline.
    fixture.reset_issue()
    wrapper_preview, wrapper_preview_output = await prepare_preview()
    fixture.calls.clear()
    wrapper_job = await forgejo_provider.prepare(
        owner,
        operation="title",
        fields={},
        request_key=str(uuid.uuid4()),
        goal_id=goal["id"],
        goal_revision=goal["revision"],
        expected_revision=1,
        preview_job_id=wrapper_preview["job_id"],
        preview_digest=digest(wrapper_preview_output),
    )
    assert wrapper_job["approval"]["status"] == "pending"
    wrapper_approved = await forgejo_provider.approve(
        owner,
        wrapper_job["job_id"],
        approval_id=wrapper_job["approval"]["id"],
        decision="approved",
        exact_ack=True,
    )
    assert wrapper_approved["approval"]["status"] == "approved"
    wrapper_done = await forgejo_provider.execute(
        owner,
        wrapper_approved["job_id"],
        expected_revision=wrapper_approved["revision"],
        fencing_token=wrapper_approved["lease"]["fencing_token"],
    )
    wrapper_calls = list(fixture.calls)
    wrapper_output = await service.native.output(owner, wrapper_done["job_id"])

    assert direct_job["job_id"] != wrapper_job["job_id"]
    assert direct_job["approval"]["id"] != wrapper_job["approval"]["id"]
    assert len(launched_browsers) == 2 and all(browser.closed for browser in launched_browsers)
    assert direct_done["status"] == "succeeded" and wrapper_done["status"] == "succeeded"
    assert direct_done["approval"]["status"] == "consumed"
    assert wrapper_done["approval"]["status"] == "consumed"
    assert direct_done["forgejo"]["cleanup"]["status"] == "verified"
    assert wrapper_done["forgejo"]["cleanup"]["status"] == "verified"
    assert direct_output["readback_title"] == _UPDATED_TITLE
    assert wrapper_output["readback_title"] == _UPDATED_TITLE
    assert direct_output["matching_title_event_ids"] and wrapper_output["matching_title_event_ids"]
    assert direct_output["no_learning"] is True and wrapper_output["no_learning"] is True
    assert wrapper_calls, "the wrapper write produced no Forgejo transport calls"
    assert wrapper_calls == direct_calls
    assert sum(method == "POST" and path == f"{page_path}/title" for method, path in wrapper_calls) == 1
