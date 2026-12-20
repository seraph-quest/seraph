"""#1316: Dedicated operator-owned Chrome profile tests (sockets denied, FakeClock)."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from src.browser.dedicated_profile import (
    DedicatedBrowserProfileState,
    DedicatedProfileError,
    dedicated_browser_profile_service,
    requires_exact_approval,
)
from src.runtime_plugins.browser_seam import EXEMPT_ROUTES
from tests.support.clock import fake_clock  # noqa: F401 - fixture
from tests.support.network import deny_sockets  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("deny_sockets")


def test_exact_approval_actions_always_required():
    for action in ("submit", "purchase", "post", "payment", "delete", "SUBMIT"):
        assert requires_exact_approval(action) is True
    for action in ("navigate", "extract", "read"):
        assert requires_exact_approval(action) is False


def test_dedicated_profile_lifecycle_kill_switch_revoke_and_containment(tmp_path, monkeypatch, fake_clock):
    monkeypatch.setattr("config.settings.settings.workspace_dir", str(tmp_path))

    closed: list[str] = []
    launched: list[Path] = []

    def fake_launcher(owner_tag: str, profile_dir: Path, origins: tuple[str, ...]) -> str:
        launched.append(profile_dir)
        return f"sess-{owner_tag[:6]}-{len(launched)}"

    dedicated_browser_profile_service.set_hooks(
        session_launcher=fake_launcher,
        session_closer=lambda sid: closed.append(sid),
    )

    # Initial state is disabled & never imports cookies
    initial = dedicated_browser_profile_service.inspect("op:alice", "sess-a")
    assert initial["configured"] is False
    assert initial["state"] == DedicatedBrowserProfileState.DISABLED.value
    assert initial["cookie_import_blocked"] is True

    # Must acknowledge dedicated-only rule
    with pytest.raises(DedicatedProfileError) as exc:
        dedicated_browser_profile_service.configure(
            "op:alice",
            "sess-a",
            profile_slug="work",
            allowed_origins=["https://example.com"],
            acknowledge_dedicated_only=False,
        )
    assert exc.value.code == "browser_profile_ack_required"

    # Rejects main Chrome / Firefox / Windows / leading-whitespace / traversal hints
    for bad_hint in (
        "~/.config/google-chrome/Default",
        "   ~/Library/Application Support/Google/Chrome",
        "~/Library/Application Support/Firefox/Profiles/abc",
        "C:\\Users\\alice\\AppData\\Local\\Google\\Chrome\\User Data",
        "../../escape",
        "/etc/passwd",
    ):
        with pytest.raises(DedicatedProfileError) as exc:
            dedicated_browser_profile_service.configure(
                "op:alice",
                "sess-a",
                profile_slug="work",
                allowed_origins=["https://example.com"],
                acknowledge_dedicated_only=True,
                profile_path_hint=bad_hint,
            )
        assert exc.value.code == "browser_profile_path_refused"

    # Rejects non-HTTPS, loopback, IPv6-literal invalid/loopback, and bad-port origins
    for bad_origin in (
        "http://example.com",
        "https://127.0.0.1",
        "https://[::1]",
        "https://example.com:notaport",
        "https://user:pass@example.com",
    ):
        with pytest.raises(DedicatedProfileError) as exc:
            dedicated_browser_profile_service.configure(
                "op:alice",
                "sess-a",
                profile_slug="work",
                allowed_origins=[bad_origin],
                acknowledge_dedicated_only=True,
            )
        assert exc.value.code == "browser_profile_origins_invalid"

    # Configure succeeds strictly inside <workspace>/browser-profiles/
    cfg = dedicated_browser_profile_service.configure(
        "op:alice",
        "sess-a",
        profile_slug="work",
        allowed_origins=["https://example.com/"],
        acknowledge_dedicated_only=True,
    )
    assert cfg["configured"] is True
    assert cfg["state"] == "ready"
    assert cfg["allowed_origins"] == ["https://example.com"]
    assert cfg["cookie_import_blocked"] is True
    profile_dir = Path(cfg["profile_dir"])
    assert profile_dir.is_dir()
    profile_dir.relative_to(tmp_path / "browser-profiles")
    # Strict private permissions on profile dir and metadata file
    assert stat.S_IMODE(profile_dir.stat().st_mode) == 0o700
    meta_files = list(profile_dir.glob("*.json"))
    assert meta_files, "expected persisted metadata JSON"
    for meta_file in meta_files:
        assert stat.S_IMODE(meta_file.stat().st_mode) == 0o600

    # Stale expected_revision conflicts fail closed with 409
    with pytest.raises(DedicatedProfileError) as exc:
        dedicated_browser_profile_service.configure(
            "op:alice",
            "sess-a",
            profile_slug="work",
            allowed_origins=["https://example.org"],
            acknowledge_dedicated_only=True,
            expected_revision=cfg["revision"] + 5,
        )
    assert exc.value.status_code == 409

    # Owner isolation: Bob does not see Alice's profile
    bob = dedicated_browser_profile_service.inspect("op:bob", "sess-b")
    assert bob["configured"] is False

    # Open session
    opened = dedicated_browser_profile_service.open_session("op:alice", "sess-a")
    assert opened["state"] == "active"
    first_session_id = opened["active_session_id"]
    assert first_session_id is not None

    # Kill switch closes active session immediately and blocks relaunch
    killed = dedicated_browser_profile_service.activate_kill_switch(
        "op:alice",
        "sess-a",
        expected_revision=opened["revision"],
    )
    assert closed == [first_session_id]
    assert killed["active_session_id"] is None
    assert killed["kill_switch_active"] is True
    assert killed["state"] == "ready"

    with pytest.raises(DedicatedProfileError) as exc:
        dedicated_browser_profile_service.open_session("op:alice", "sess-a")
    assert exc.value.code == "browser_profile_kill_switch_active"

    # Reset kill switch allows relaunch
    reset = dedicated_browser_profile_service.reset_kill_switch(
        "op:alice",
        "sess-a",
        expected_revision=killed["revision"],
    )
    assert reset["kill_switch_active"] is False
    reopened = dedicated_browser_profile_service.open_session("op:alice", "sess-a")
    second_session_id = reopened["active_session_id"]
    assert reopened["state"] == "active"

    # Revoke closes active session permanently and blocks reconfigure/reopen
    revoked = dedicated_browser_profile_service.revoke(
        "op:alice",
        "sess-a",
        expected_revision=reopened["revision"],
    )
    assert closed == [first_session_id, second_session_id]
    assert revoked["state"] == "revoked"
    assert revoked["kill_switch_active"] is True
    assert revoked["revoked_at"] is not None

    with pytest.raises(DedicatedProfileError) as exc:
        dedicated_browser_profile_service.open_session("op:alice", "sess-a")
    assert exc.value.code == "browser_profile_revoked"

    # Reconfigure after revoke fails closed with 409
    with pytest.raises(DedicatedProfileError) as exc:
        dedicated_browser_profile_service.configure(
            "op:alice",
            "sess-a",
            profile_slug="work",
            allowed_origins=["https://example.com"],
            acknowledge_dedicated_only=True,
        )
    assert exc.value.status_code == 409
    assert exc.value.code == "browser_profile_revoked"

    # Restart persistence: clearing in-memory _records reloads revoked state from disk
    dedicated_browser_profile_service._records.clear()
    reloaded = dedicated_browser_profile_service.inspect("op:alice", "sess-a")
    assert reloaded["configured"] is True
    assert reloaded["state"] == "revoked"
    assert reloaded["kill_switch_active"] is True
    with pytest.raises(DedicatedProfileError) as exc:
        dedicated_browser_profile_service.open_session("op:alice", "sess-a")
    assert exc.value.code == "browser_profile_revoked"


def test_dedicated_profile_closer_error_latches_and_persists_unclosed_session(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.settings.workspace_dir", str(tmp_path))

    def fake_launcher(owner_tag: str, _profile_dir: Path, _origins: tuple[str, ...]) -> str:
        return f"sess-fail-{owner_tag[:6]}"

    def failing_closer(_session_id: str) -> None:
        raise RuntimeError("browser crashed during close")

    dedicated_browser_profile_service.set_hooks(
        session_launcher=fake_launcher,
        session_closer=failing_closer,
    )

    dedicated_browser_profile_service.configure(
        "op:carol",
        "sess-c",
        profile_slug="everyday",
        allowed_origins=["https://example.com"],
        acknowledge_dedicated_only=True,
    )
    opened = dedicated_browser_profile_service.open_session("op:carol", "sess-c")
    active_sid = opened["active_session_id"]

    with pytest.raises(DedicatedProfileError) as exc:
        dedicated_browser_profile_service.activate_kill_switch(
            "op:carol",
            "sess-c",
            expected_revision=opened["revision"],
        )
    assert exc.value.code == "browser_profile_close_failed"
    assert exc.value.status_code == 500

    # Clear memory cache to verify latch + unclosed_session_id persisted to disk
    dedicated_browser_profile_service._records.clear()
    after = dedicated_browser_profile_service.inspect("op:carol", "sess-c")
    assert after["kill_switch_active"] is True
    assert after["unclosed_session_id"] == active_sid

    with pytest.raises(DedicatedProfileError) as exc:
        dedicated_browser_profile_service.open_session("op:carol", "sess-c")
    assert exc.value.code in {"browser_profile_kill_switch_active", "browser_profile_session_unclosed"}


def test_dedicated_profile_exempt_routes_registered():
    assert ("GET", r"/api/browser/dedicated-profile") in EXEMPT_ROUTES
    assert ("POST", r"/api/browser/dedicated-profile/kill-switch") in EXEMPT_ROUTES
    assert ("POST", r"/api/browser/dedicated-profile/revoke") in EXEMPT_ROUTES


def test_dedicated_profile_refuses_symlink_directory(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.settings.workspace_dir", str(tmp_path))
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "browser-profiles").symlink_to(outside)

    with pytest.raises(DedicatedProfileError) as exc:
        dedicated_browser_profile_service.configure(
            "op:alice",
            "sess-a",
            profile_slug="work",
            allowed_origins=[],
            acknowledge_dedicated_only=True,
        )
    assert exc.value.code == "browser_profile_symlink_refused"


@pytest.mark.asyncio
async def test_dedicated_profile_api_roundtrip(client, monkeypatch, tmp_path):
    monkeypatch.setattr("config.settings.settings.workspace_dir", str(tmp_path))

    get_resp = await client.get("/api/browser/dedicated-profile")
    assert get_resp.status_code == 200
    assert get_resp.json()["state"] == "disabled"
    assert get_resp.json()["cookie_import_blocked"] is True

    cfg_resp = await client.post(
        "/api/browser/dedicated-profile/configure",
        json={
            "profile_slug": "everyday",
            "allowed_origins": ["https://news.ycombinator.com"],
            "acknowledge_dedicated_only": True,
        },
    )
    assert cfg_resp.status_code == 200, cfg_resp.text
    rev = cfg_resp.json()["revision"]

    kill_resp = await client.post(
        "/api/browser/dedicated-profile/kill-switch",
        json={"expected_revision": rev},
    )
    assert kill_resp.status_code == 200
    assert kill_resp.json()["kill_switch_active"] is True

    rev_resp = await client.post(
        "/api/browser/dedicated-profile/revoke",
        json={"expected_revision": kill_resp.json()["revision"]},
    )
    assert rev_resp.status_code == 200
    assert rev_resp.json()["state"] == "revoked"
