"""Tests for settings API — GET/PUT interruption mode."""

import asyncio
import json
import stat
import threading
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio

from config.settings import settings
from src.api.settings import _screen_artifact_summary
from src.db.models import UserProfile
from src.execution.repo_sandbox import executor_posture_digest
from src.observer.context import CurrentContext
from tests.support.clock import fake_clock  # noqa: F401 - fixture
from tests.support.sync import wait_until


@pytest.fixture(autouse=True)
def summaries_bounded_only_by_the_test_clock(fake_clock):  # noqa: F811
    """#1404: every test here runs on the fake clock.

    ``/api/settings/artifact-storage`` bounds each summary with a 0.25 s
    ``get_clock().wait_for`` (#670). On the real clock a loaded runner could
    expire a bound a test expects to finish. On the fake clock a bound fires
    only when a test advances it, so the tests that read real summaries get
    them, and the tests of the timed-out path expire the bound on purpose.
    """
    return fake_clock


async def _expire_summary_bounds(clock, request, *, parked):
    """Advance the clock past the summary bounds once exactly the ``parked`` summaries hold one.

    The other summaries finish on their own and release their timers first, so
    the advance can only expire the summaries the test is holding.
    """
    from src.api import settings as settings_api
    await wait_until(lambda: request.done() or (parked() and len(clock.pending_deadlines()) == parked.count),
                     what="the held summaries park on their bounds", state=lambda: clock)
    assert not request.done(), "the endpoint answered before its held summaries timed out"
    clock.advance(max(settings_api._SCREENSHOT_FOLDER_SUMMARY_TIMEOUT_S,
                      settings_api._SCREENSHOT_PIPELINE_SUMMARY_TIMEOUT_S))
    return await request


@pytest.fixture(autouse=True)
def isolate_settings_api_auth_boundary(monkeypatch):
    """Keep settings route tests on the explicit synthetic test identity.

    Managed test commands may inherit a live ``.env.dev`` auth secret.  These
    tests intentionally exercise the unauthenticated test surface; isolate
    that behavior here without changing production middleware or credentials.
    """

    monkeypatch.setattr(settings, "deployment_environment", "test")
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", True)
    monkeypatch.setattr(settings, "operator_auth_secret", "")
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test,localhost,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", "http://localhost:3001")


@pytest.mark.asyncio
async def test_get_interruption_mode(client):
    # Reset context_manager to a fresh default so the test is time-independent
    fresh = CurrentContext()
    with patch("src.api.settings.context_manager.get_context", return_value=fresh):
        resp = await client.get("/api/settings/interruption-mode")
    assert resp.status_code == 200
    data = resp.json()
    assert data["mode"] == "balanced"
    assert data["attention_budget_remaining"] == 5
    assert data["user_state"] == "available"


@pytest.mark.asyncio
async def test_put_interruption_mode_focus(client, async_db):
    # Create a profile first
    async with async_db() as db:
        db.add(UserProfile(id="singleton"))

    resp = await client.put(
        "/api/settings/interruption-mode",
        json={"mode": "focus"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["mode"] == "focus"
    assert data["attention_budget_remaining"] == 0


@pytest.mark.asyncio
async def test_put_interruption_mode_active(client, async_db):
    async with async_db() as db:
        db.add(UserProfile(id="singleton"))

    resp = await client.put(
        "/api/settings/interruption-mode",
        json={"mode": "active"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["mode"] == "active"
    assert data["attention_budget_remaining"] == 15


@pytest.mark.asyncio
async def test_put_invalid_mode_422(client):
    resp = await client.put(
        "/api/settings/interruption-mode",
        json={"mode": "invalid_mode"},
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_budget_resets_on_mode_change(client, async_db):
    """Changing mode should reset budget to the new mode's default."""
    async with async_db() as db:
        db.add(UserProfile(id="singleton"))

    # Set to active (budget=15)
    resp = await client.put(
        "/api/settings/interruption-mode",
        json={"mode": "active"},
    )
    assert resp.json()["attention_budget_remaining"] == 15

    # Switch to balanced (budget=5)
    resp = await client.put(
        "/api/settings/interruption-mode",
        json={"mode": "balanced"},
    )
    assert resp.json()["attention_budget_remaining"] == 5


@pytest.mark.asyncio
async def test_get_reflects_put(client, async_db):
    """GET should reflect the mode set by PUT."""
    async with async_db() as db:
        db.add(UserProfile(id="singleton"))

    await client.put(
        "/api/settings/interruption-mode",
        json={"mode": "focus"},
    )

    resp = await client.get("/api/settings/interruption-mode")
    assert resp.json()["mode"] == "focus"


@pytest.mark.asyncio
async def test_repo_sandbox_settings_are_typed_bounded_and_fail_closed(client, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path / "workspace"))
    monkeypatch.setattr(settings, "repo_sandbox", settings.repo_sandbox.model_copy(update={
        "enabled": False,
        "docker_socket": "",
        "worker_image_digest": "",
        "profile": "repo-python-pytest-v1",
    }))

    response = await client.get("/api/settings/repo-sandbox")
    assert response.status_code == 200
    payload = response.json()
    assert payload["profile"] == "repo-python-pytest-v1"
    assert payload["limits_editable"] is False
    assert payload["status"] == "blocked"
    assert payload["preflight"]["ok"] is False
    assert "max_cpu_seconds" in payload["limits"]

    # Persisting an explicitly disabled profile is allowed before host
    # provisioning; the readiness result remains blocked and no Docker call is
    # implied by the settings write.
    saved = await client.put(
        "/api/settings/repo-sandbox",
        json={"enabled": False},
    )
    assert saved.status_code == 200
    assert saved.json()["enabled"] is False
    assert (tmp_path / "workspace" / "artifacts" / "repo-sandbox" / "settings.json").stat().st_mode & 0o777 == 0o600

    invalid = await client.put(
        "/api/settings/repo-sandbox",
        json={"enabled": True, "docker_socket": "tcp://127.0.0.1:2375"},
    )
    assert invalid.status_code == 422


@pytest.mark.asyncio
async def test_local_repo_settings_show_preparation_without_probing_docker(client, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    monkeypatch.setattr(
        settings,
        "repo_sandbox",
        settings.repo_sandbox.model_copy(
            update={
                "enabled": True,
                "executor_kind": "local",
                "docker_socket": "",
                "worker_image_digest": "",
                "profile": "repo-python-pytest-v1",
            }
        ),
    )
    local_preflight = SimpleNamespace(
        ok=True,
        status="verified",
        reason="",
        as_receipt=lambda: {
            "ok": True,
            "status": "verified",
            "reason": "",
            "operator_visible": True,
            "posture": {
                "kind": "local",
                "profile": "repo-python-pytest-v1",
                "isolation_claim": "none",
                "network_isolation": "not_verified",
                "resource_enforcement": "admission_and_wall_timeout_only",
            },
        },
    )
    monkeypatch.setattr(
        "src.execution.repo_sandbox.LocalRepoRepairExecutor.preflight",
        lambda _executor: local_preflight,
    )
    monkeypatch.setattr(
        "src.api.settings.RootlessDockerRepoSandbox.preflight",
        lambda _executor: (_ for _ in ()).throw(AssertionError("Docker was probed")),
    )

    response = await client.get("/api/settings/repo-sandbox")

    assert response.status_code == 200
    payload = response.json()
    assert payload["executor_kind"] == "local"
    assert payload["preparation_ready"] is True
    assert payload["execution_ready"] is False
    assert payload["status"] == "blocked"
    assert payload["status_reason"] == "local_host_approval_required"
    assert payload["legacy_repo_change_preflight"]["status"] == "not_selected"


@pytest.mark.asyncio
@pytest.mark.parametrize("executor_kind", ["local", "docker_rootless", "docker_rootful"])
async def test_repo_sandbox_settings_real_blocked_postures_are_complete(
    client,
    tmp_path,
    monkeypatch,
    executor_kind,
):
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    monkeypatch.setattr(
        settings,
        "repo_sandbox",
        settings.repo_sandbox.model_copy(
            update={
                "enabled": False,
                "executor_kind": executor_kind,
                "docker_socket": "",
                "worker_image_digest": "",
                "profile": "repo-python-pytest-v1",
            }
        ),
    )

    responses = [await client.get("/api/settings/repo-sandbox")]
    responses.append(
        await client.put(
            "/api/settings/repo-sandbox",
            json={"enabled": False, "executor_kind": executor_kind},
        )
    )

    for response in responses:
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["executor_kind"] == executor_kind
        assert payload["status"] == "blocked"
        assert payload["preparation_ready"] is False
        assert payload["execution_ready"] is False
        assert payload["executor_posture_digest_basis"] == "executor_posture_raw"
        assert isinstance(payload["executor_posture_raw"], dict)
        assert payload["executor_posture_digest"] == executor_posture_digest(payload["executor_posture_raw"])
        posture = payload["executor_posture"]
        assert {
            "kind",
            "profile",
            "isolation_claim",
            "network_isolation",
            "resource_enforcement",
            "image_digest",
            "limits_digest",
            "local_host_execution_required",
        }.issubset(posture)
        if executor_kind == "local":
            assert posture["host_access"] == "explicit_job_approval_required"
            assert posture["isolation_claim"] == "none"
            assert posture["network_isolation"] == "not_verified"
            assert posture["resource_enforcement"] == "admission_and_wall_timeout_only"
            assert posture["local_host_execution_required"] is True
        else:
            assert posture["isolation_claim"] == "unverified"
            assert posture["network_isolation"] == "unverified"
            assert posture["resource_enforcement"] == "unverified"
            assert posture["local_host_execution_required"] is False


@pytest.mark.asyncio
async def test_local_repo_settings_actual_preflight_preserves_blocked_host_boundary(
    client,
    tmp_path,
    monkeypatch,
):
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    monkeypatch.setattr(
        settings,
        "repo_sandbox",
        settings.repo_sandbox.model_copy(
            update={
                "enabled": True,
                "executor_kind": "local",
                "docker_socket": "",
                "worker_image_digest": "",
                "profile": "repo-python-pytest-v1",
            }
        ),
    )

    response = await client.get("/api/settings/repo-sandbox")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["preparation_ready"] is True
    assert payload["execution_ready"] is False
    assert payload["status"] == "blocked"
    assert payload["status_reason"] == "local_host_approval_required"
    assert payload["executor_posture"]["host_access"] == "explicit_job_approval_required"


@pytest.mark.asyncio
async def test_repo_sandbox_settings_write_repairs_owned_descendants_only(client, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    artifacts = workspace / "artifacts"
    settings_dir = artifacts / "repo-sandbox"
    workspace.mkdir(mode=0o700)
    artifacts.mkdir()
    settings_dir.mkdir()
    workspace.chmod(0o700)
    artifacts.chmod(0o775)
    settings_dir.chmod(0o775)
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    monkeypatch.setattr(settings, "repo_sandbox", settings.repo_sandbox.model_copy(update={
        "enabled": False,
        "docker_socket": "",
        "worker_image_digest": "",
        "profile": "repo-python-pytest-v1",
    }))

    saved = await client.put("/api/settings/repo-sandbox", json={"enabled": False})

    assert saved.status_code == 200
    assert stat.S_IMODE(workspace.stat().st_mode) == 0o700
    assert stat.S_IMODE(artifacts.stat().st_mode) == 0o700
    assert stat.S_IMODE(settings_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((settings_dir / "settings.json").stat().st_mode) == 0o600


@pytest.mark.asyncio
async def test_repo_sandbox_settings_broad_workspace_returns_bounded_recovery_reason(client, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o775)
    workspace.chmod(0o775)
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    monkeypatch.setattr(settings, "repo_sandbox", settings.repo_sandbox.model_copy(update={
        "enabled": False,
        "docker_socket": "",
        "worker_image_digest": "",
        "profile": "repo-python-pytest-v1",
    }))

    failed = await client.put("/api/settings/repo-sandbox", json={"enabled": False})

    assert failed.status_code == 503
    detail = failed.json()["detail"]
    assert detail["code"] == "repo_sandbox_settings_persist_failed"
    assert detail["reason"] == "Use a private canonical workspace owned by the current user with non-group-writable ancestors, then retry."
    assert "OSError" not in str(detail)
    assert stat.S_IMODE(workspace.stat().st_mode) == 0o775


@pytest.mark.asyncio
async def test_repo_sandbox_settings_persist_failure_reason_is_static_and_actionable(client, monkeypatch):
    monkeypatch.setattr(
        "src.api.settings._persist_repo_sandbox_settings",
        lambda _value: (_ for _ in ()).throw(OSError("private path and secret details")),
    )

    failed = await client.put("/api/settings/repo-sandbox", json={"enabled": False})

    assert failed.status_code == 503
    detail = failed.json()["detail"]
    assert detail == {
        "code": "repo_sandbox_settings_persist_failed",
        "reason": "Use a private canonical workspace owned by the current user with non-group-writable ancestors, then retry.",
    }


@pytest.mark.asyncio
async def test_repo_sandbox_settings_loader_rejects_corruption_and_symlink(client, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    settings_dir = workspace / "artifacts" / "repo-sandbox"
    settings_dir.mkdir(mode=0o700, parents=True)
    for directory in (workspace, workspace / "artifacts", settings_dir):
        directory.chmod(0o700)
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    monkeypatch.setattr(settings, "repo_sandbox", settings.repo_sandbox.model_copy(update={
        "enabled": True,
        "docker_socket": "unix:///run/user/1000/docker.sock",
        "worker_image_digest": "registry.example/worker@sha256:" + "a" * 64,
        "profile": "repo-python-pytest-v1",
    }))

    persisted = settings_dir / "settings.json"
    persisted.write_text("{not-json", encoding="utf-8")
    persisted.chmod(0o600)
    corrupt = await client.get("/api/settings/repo-sandbox")
    assert corrupt.status_code == 200
    assert corrupt.json()["enabled"] is False
    assert corrupt.json()["configuration_error"] == "repo_sandbox_settings_invalid"
    assert corrupt.json()["status"] == "blocked"

    persisted.unlink()
    target = settings_dir / "real-settings.json"
    target.write_text(json.dumps({
        "enabled": True,
        "docker_socket": "unix:///run/user/1000/docker.sock",
        "worker_image_digest": "registry.example/worker@sha256:" + "a" * 64,
        "profile": "repo-python-pytest-v1",
    }), encoding="utf-8")
    target.chmod(0o600)
    persisted.symlink_to(target.name)
    linked = await client.get("/api/settings/repo-sandbox")
    assert linked.status_code == 200
    assert linked.json()["enabled"] is False
    assert linked.json()["configuration_error"] == "repo_sandbox_settings_symlinked"
    assert linked.json()["status"] == "blocked"


@pytest.mark.asyncio
async def test_artifact_storage_settings_exposes_safe_operator_posture(client, tmp_path, monkeypatch):
    with (
        patch.object(settings, "report_archive_dir", str(tmp_path / "reports")),
        patch.object(settings, "end_of_day_report_enabled", True),
        patch.object(settings, "end_of_day_report_hour", 21),
        patch.object(settings, "end_of_day_report_llm_enabled", False),
        patch.object(settings, "email_reports_enabled", True),
        patch.object(settings, "email_reports_preview_required", True),
        patch.object(settings, "smtp_host", "smtp.example.test"),
        patch.object(settings, "smtp_password", "secret-password"),
        patch.object(settings, "email_reports_to", "user@example.test"),
        patch.object(settings, "email_reports_from", ""),
        patch.object(settings, "email_reports_to_allowlist", "hash-value"),
        patch.object(settings, "workspace_dir", str(tmp_path / "workspace")),
        patch.object(settings, "local_llm_api_base", ""),
        patch.object(settings, "local_vlm_base_url", ""),
        patch.object(settings, "local_vlm_model", ""),
        patch.object(settings, "seraph_vlm_base_url", ""),
        patch.object(settings, "screen_analysis_provider", ""),
    ):
        resp = await client.get("/api/settings/artifact-storage")

    assert resp.status_code == 200
    data = resp.json()
    assert data["screen"]["analysis_enabled"] is True
    assert data["screen"]["provider"] == ""
    assert data["screen"]["model"] == ""
    assert "capture_mode" not in data["screen"]
    assert "daemon_status" not in data["screen"]
    assert "archive_dir" not in data["screen"]
    assert "preservation_enabled" not in data["screen"]
    assert data["reports"]["archive_dir"].endswith("/reports")
    assert data["reports"]["exists"] is True
    assert data["reports"]["writable"] is True
    assert data["reports"]["creation_error"] is None
    assert stat.S_IMODE((tmp_path / "reports").stat().st_mode) == 0o700
    assert data["reports"]["analysis_provider"] == "llm_disabled"
    assert data["reports"]["receipt_count"] == 0
    assert data["local_runtime"]["gateway_configured"] is False
    assert {profile["id"] for profile in data["local_runtime"]["profiles"]} >= {
        "screenshot_fast",
        "report_thinking",
        "chat_thinking",
    }
    assert data["local_runtime"]["profile_proof"]["status"] == "missing"
    assert data["local_runtime"]["profile_proof"]["safe_for_single_backend_profile_routing"] is False
    assert data["email"]["enabled"] is True
    assert data["email"]["smtp_configured"] is True
    assert data["email"]["sender_configured"] is False
    assert "secret-password" not in str(data)


@pytest.mark.asyncio
async def test_screen_analysis_settings_rejects_retired_local_vlm_and_exposes_folder(client, tmp_path, monkeypatch):
    screenshot_root = tmp_path / "captures"
    screenshot_root.mkdir()
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(screenshot_root))
    with (
        patch.object(settings, "workspace_dir", str(tmp_path / "workspace")),
        patch.object(settings, "screen_analysis_provider", "local-vlm"),
        patch.object(settings, "local_vlm_model", "gemma-local"),
    ):
        resp = await client.get("/api/settings/screen-analysis")

    assert resp.status_code == 200
    data = resp.json()
    assert data["provider"] == ""
    assert data["model"] == ""
    assert data["screenshot_folder"] == str(screenshot_root.resolve())
    assert data["screenshot_folder_source"] == "SERAPH_SCREENSHOT_FOLDER"


@pytest.mark.asyncio
async def test_artifact_storage_marks_legacy_gpu_vlm_runtime_inactive(client, tmp_path, monkeypatch):
    screenshot_root = tmp_path / "captures"
    screenshot_root.mkdir()
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(screenshot_root))
    with (
        patch.object(settings, "workspace_dir", str(tmp_path / "workspace")),
        patch.object(settings, "screen_analysis_provider", "local-vlm"),
        patch.object(settings, "local_model", "openai/unsloth/gemma-4-26B-A4B-it-qat-GGUF"),
        patch.object(settings, "local_llm_api_base", ""),
        patch.object(settings, "seraph_vlm_mode", "gpu-server"),
        patch.object(settings, "seraph_vlm_base_url", "http://192.168.1.26:8001"),
        patch.object(settings, "seraph_vlm_backend_url", "http://192.168.1.26:8000/v1"),
        patch.object(settings, "seraph_vlm_api_key", "secret-token"),
    ):
        resp = await client.get("/api/settings/artifact-storage")

    assert resp.status_code == 200
    data = resp.json()
    runtime = data["local_runtime"]["vlm_runtime"]
    assert runtime["mode"] == "gpu-server"
    assert runtime["active"] is False
    assert runtime["disabled_reason"] == "local_vlm_disabled_near_tee_only"
    assert runtime["base_url"] == "http://192.168.1.26:8001"
    assert runtime["backend_url"] == "http://192.168.1.26:8000/v1"
    assert runtime["chat_api_base"] == "http://192.168.1.26:8001/v1"
    assert runtime["chat_completion_endpoint"] == "http://192.168.1.26:8001/v1/chat/completions"
    assert runtime["chat_health_endpoint"] == "http://192.168.1.26:8001/health/chat"
    assert runtime["queue_status_endpoint"] == "http://192.168.1.26:8001/queue/status"
    assert runtime["api_key_configured"] is True
    assert runtime["live_probe"]["checked"] is False
    assert runtime["live_probe"]["reason"] == "deferred_fast_metadata"
    assert data["screenshot_folder"]["analysis"]["runtime"] == runtime
    assert data["local_runtime"]["gateway_configured"] is True
    assert data["local_runtime"]["vlm_base_url_configured"] is True
    assert "secret-token" not in str(data)


@pytest.mark.asyncio
async def test_artifact_storage_does_not_wait_for_live_vlm_probe(client, tmp_path, monkeypatch):
    screenshot_root = tmp_path / "captures"
    screenshot_root.mkdir()
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(screenshot_root))
    with (
        patch.object(settings, "workspace_dir", str(tmp_path / "workspace")),
        patch.object(settings, "screen_analysis_provider", "local-vlm"),
        patch.object(settings, "seraph_vlm_mode", "gpu-server"),
        patch.object(settings, "seraph_vlm_base_url", "http://192.168.1.26:8001"),
        patch("src.vlm_runtime.probe_effective_vlm_runtime", side_effect=AssertionError("live probe should not run")),
    ):
        resp = await client.get("/api/settings/artifact-storage")

    assert resp.status_code == 200
    runtime = resp.json()["local_runtime"]["vlm_runtime"]
    assert runtime["live_probe"]["checked"] is False
    assert runtime["live_probe"]["reason"] == "deferred_fast_metadata"


@pytest.mark.asyncio
async def test_artifact_storage_returns_env_folder_when_pipeline_summary_times_out(
    client,
    tmp_path,
    monkeypatch,
    fake_clock,  # noqa: F811
):
    from src.observer import screenshot_folder_source

    screenshot_root = tmp_path / "captures"
    screenshot_root.mkdir()
    (screenshot_root / "capture.png").write_bytes(b"png bytes")
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(screenshot_root))
    monkeypatch.setitem(screenshot_folder_source._PERSISTENCE_STATS, "db_lock_retries", 7)
    monkeypatch.setitem(screenshot_folder_source._PERSISTENCE_STATS, "selection_db_lock_failures", 2)

    # The pipeline summary never finishes on its own, so a timed-out response
    # proves the endpoint abandoned it instead of waiting. The bound fires
    # because the test advances the clock past it, never because of load
    # (#1191, #1404).
    pipeline_events = {"started": 0, "cancelled": 0, "completed": 0}

    async def slow_pipeline_summary(root=None):
        pipeline_events["started"] += 1
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pipeline_events["cancelled"] += 1
            raise
        pipeline_events["completed"] += 1
        return {}

    def held():
        return pipeline_events["started"] == 1
    held.count = 1

    with (
        patch.object(settings, "workspace_dir", str(tmp_path / "workspace")),
        patch.object(settings, "screen_analysis_provider", "local-vlm"),
        patch("src.api.settings._screenshot_folder_pipeline_summary", slow_pipeline_summary),
    ):
        # The production bound expires only when the test clock passes it (#1404).
        request = asyncio.ensure_future(client.get("/api/settings/artifact-storage"))
        resp = await _expire_summary_bounds(fake_clock, request, parked=held)

    assert resp.status_code == 200
    assert pipeline_events == {"started": 1, "cancelled": 1, "completed": 0}
    data = resp.json()
    assert data["screenshot_folder"]["path"] == str(screenshot_root.resolve())
    assert data["screenshot_folder"]["path_source"] == "SERAPH_SCREENSHOT_FOLDER"
    assert data["screenshot_folder"]["image_count"] == 1
    assert data["screenshot_folder"]["analysis"]["latest_failure"] == "analysis metadata timed out"
    assert data["screenshot_folder"]["analysis"]["persistence"]["db_lock_retries"] == 7
    assert data["screenshot_folder"]["analysis"]["persistence"]["selection_db_lock_failures"] == 2


@pytest.mark.asyncio
async def test_artifact_storage_returns_partial_status_when_screenshot_summaries_are_slow(
    client,
    tmp_path,
    monkeypatch,
    fake_clock,  # noqa: F811
):
    screenshot_root = tmp_path / "captures"
    screenshot_root.mkdir()
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(screenshot_root))

    # Both summaries block until the test releases them, so they cannot
    # finish while the request is in flight. A partial response proves the
    # endpoint answered from its timeout fallbacks instead of waiting for the
    # slow work; the bounds fire because the test advances the clock past
    # them, never because of load (#1191, #1404).
    release_folder_summary = threading.Event()
    folder_summary_started = threading.Event()
    folder_summary_finished = threading.Event()
    pipeline_events = {"started": 0, "cancelled": 0, "completed": 0}

    def slow_folder_summary(_root):
        folder_summary_started.set()
        try:
            release_folder_summary.wait()
            return {}
        finally:
            folder_summary_finished.set()

    async def slow_pipeline_summary(root=None):
        pipeline_events["started"] += 1
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pipeline_events["cancelled"] += 1
            raise
        pipeline_events["completed"] += 1
        return {}

    def held():
        return folder_summary_started.is_set() and pipeline_events["started"] == 1
    held.count = 2

    try:
        with (
            patch.object(settings, "workspace_dir", str(tmp_path / "workspace")),
            patch.object(settings, "screen_analysis_provider", "local-vlm"),
            patch("src.api.settings._screenshot_folder_summary", slow_folder_summary),
            patch("src.api.settings._screenshot_folder_pipeline_summary", slow_pipeline_summary),
        ):
            # Both production bounds expire only when the test clock passes them (#1404).
            request = asyncio.ensure_future(client.get("/api/settings/artifact-storage"))
            resp = await _expire_summary_bounds(fake_clock, request, parked=held)
            # The response is complete while the filesystem summary is still
            # blocked and the pipeline summary was abandoned, not awaited.
            assert not folder_summary_finished.is_set()
            assert pipeline_events == {"started": 1, "cancelled": 1, "completed": 0}
    finally:
        # Let the abandoned worker thread return instead of outliving the test.
        release_folder_summary.set()

    assert resp.status_code == 200
    data = resp.json()
    assert data["screenshot_folder"]["summary_status"] == "partial"
    assert data["screenshot_folder"]["summary_failure"] == "summary_timeout"
    assert data["screenshot_folder"]["analysis"]["metadata_status"] == "partial"
    assert data["screenshot_folder"]["analysis"]["metadata_failure"] == "analysis metadata timed out"
    assert data["screenshot_folder"]["analysis"]["latest_failure"] == "analysis metadata timed out"


@pytest.mark.asyncio
async def test_health_and_sessions_stay_fast_when_artifact_summaries_are_slow(
    client,
    tmp_path,
    monkeypatch,
):
    screenshot_root = tmp_path / "captures"
    screenshot_root.mkdir()
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(screenshot_root))

    # Both artifact summaries block until the test releases them. Health and
    # sessions answering at all proves they do not wait on that slow work;
    # the call counts prove they never reach it. No wall-clock bound (#1191).
    release_folder_summary = threading.Event()
    calls = {"folder": 0, "pipeline": 0}

    def slow_folder_summary(_root):
        calls["folder"] += 1
        release_folder_summary.wait()
        return {}

    async def slow_pipeline_summary(root=None):
        calls["pipeline"] += 1
        await asyncio.Event().wait()
        return {}

    try:
        with (
            patch.object(settings, "workspace_dir", str(tmp_path / "workspace")),
            patch("src.api.settings._screenshot_folder_summary", slow_folder_summary),
            patch("src.api.settings._screenshot_folder_pipeline_summary", slow_pipeline_summary),
        ):
            health_resp = await client.get("/health")
            sessions_resp = await client.get("/api/sessions")
    finally:
        release_folder_summary.set()

    assert health_resp.status_code == 200
    assert sessions_resp.status_code == 200
    assert calls == {"folder": 0, "pipeline": 0}


@pytest.mark.asyncio
async def test_artifact_storage_prefers_seraph_screen_archive_env(client, tmp_path, monkeypatch):
    preferred = tmp_path / "seraph-screen"
    fallback = tmp_path / "fallback-screen"
    monkeypatch.setenv("SERAPH_SCREEN_CAPTURE_ARCHIVE_DIR", str(preferred))
    with (
        patch.object(settings, "workspace_dir", str(tmp_path / "workspace")),
        patch.object(settings, "screen_capture_archive_dir", str(fallback)),
    ):
        resp = await client.get("/api/settings/artifact-storage")

    assert resp.status_code == 200
    data = resp.json()
    assert "archive_dir" not in data["screen"]
    assert str(preferred) not in str(data["screen"])
    assert str(fallback) not in str(data["screen"])


@pytest.mark.asyncio
async def test_artifact_storage_exposes_screenshot_folder_status(client, async_db, tmp_path, monkeypatch):
    from src.db.models import MemoryEpisode, MemoryEpisodeType, ScreenObservation
    from src.observer import screenshot_folder_source

    screenshot_root = tmp_path / "screenshots"
    screenshot_root.mkdir()
    (screenshot_root / "capture-1.png").write_bytes(b"png bytes")
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(screenshot_root))
    monkeypatch.setitem(screenshot_folder_source._PERSISTENCE_STATS, "db_lock_retries", 3)
    monkeypatch.setitem(screenshot_folder_source._PERSISTENCE_STATS, "persistence_db_lock_failures", 1)
    observed_at = datetime(2026, 6, 30, 9, 5, tzinfo=timezone.utc)
    async with async_db() as db:
        db.add(
            ScreenObservation(
                timestamp=observed_at,
                app_name="Screenshot Folder",
                window_title="capture-1.png",
                activity_type="screen",
                summary="Screenshot image ingested.",
                details_json=json.dumps(
                    [
                        "capture_artifacts:"
                        + json.dumps(
                            {
                                "provider": "screenshot_folder",
                                "screenshot_folder": str(screenshot_root),
                                "image_path": str(screenshot_root / "capture-1.png"),
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                        "screenshot_visual_run:"
                        + json.dumps(
                            {
                                "schema_version": "seraph.screenshot_visual_dedupe.v1",
                                "representative_path": str(screenshot_root / "capture-1.png"),
                                "first_seen": observed_at.isoformat(),
                                "last_seen": datetime(2026, 6, 30, 9, 10, tzinfo=timezone.utc).isoformat(),
                                "suppressed_count": 4,
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                        "screenshot_analysis_status:"
                        + json.dumps(
                            {
                                "status": "failed",
                                "provider": "local-vlm",
                                "model": "gemma",
                                "reason": "provider unavailable",
                                "recorded_at": observed_at.isoformat(),
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                    ]
                ),
            )
        )
        old_root = screenshot_root / "captures"
        db.add(
            ScreenObservation(
                timestamp=observed_at,
                app_name="Screenshot Folder",
                window_title="old-root.png",
                activity_type="screen",
                summary="Old root screenshot.",
                details_json=json.dumps(
                    [
                        "capture_artifacts:"
                        + json.dumps(
                            {
                                "provider": "screenshot_folder",
                                "screenshot_folder": str(old_root),
                                "image_path": str(old_root / "old-root.png"),
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                        "screenshot_analysis_status:"
                        + json.dumps(
                            {
                                "status": "pending",
                                "reason": "queued_for_analysis",
                                "recorded_at": observed_at.isoformat(),
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                    ]
                ),
            )
        )
        db.add(
            ScreenObservation(
                timestamp=observed_at,
                app_name="Screenshot Folder",
                window_title="missing.png",
                activity_type="screen",
                summary="Missing screenshot.",
                details_json=json.dumps(
                    [
                        "capture_artifacts:"
                        + json.dumps(
                            {
                                "provider": "screenshot_folder",
                                "screenshot_folder": str(screenshot_root),
                                "image_path": str(screenshot_root / "missing.png"),
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                        "screenshot_analysis_status:"
                        + json.dumps(
                            {
                                "status": "source_missing",
                                "reason": "image file not found",
                                "recorded_at": observed_at.isoformat(),
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                    ]
                ),
            )
        )
        db.add(
            MemoryEpisode(
                episode_type=MemoryEpisodeType.observer,
                source_tool_name="screenshot_observation_digest",
                summary="Screenshot digest",
                content="Screenshot digest",
                observed_at=datetime(2026, 6, 30, 9, 30, tzinfo=timezone.utc),
            )
        )

    with patch.object(settings, "screenshot_folder_ingest_enabled", True):
        resp = await client.get("/api/settings/artifact-storage")

    assert resp.status_code == 200
    data = resp.json()
    assert "framekeeper" not in data
    assert data["screenshot_folder"]["provider"] == "screenshot_folder"
    assert data["screenshot_folder"]["path"] == str(screenshot_root)
    assert data["screenshot_folder"]["path_source"] == "SERAPH_SCREENSHOT_FOLDER"
    assert data["screenshot_folder"]["status"] == "ready"
    assert data["screenshot_folder"]["image_count"] == 1
    assert data["screenshot_folder"]["last_image_at_source"] == "file_mtime"
    assert data["screenshot_folder"]["stored_artifacts"] == ["image"]
    assert data["screenshot_folder"]["analysis"]["observation_count"] == 1
    assert data["screenshot_folder"]["analysis"]["total_observation_count"] == 3
    assert data["screenshot_folder"]["analysis"]["analysis_failures"] == 1
    assert data["screenshot_folder"]["analysis"]["analysis_backlog"] == 0
    assert data["screenshot_folder"]["analysis"]["stale_count"] == 2
    assert data["screenshot_folder"]["analysis"]["source_missing_count"] == 1
    assert data["screenshot_folder"]["analysis"]["stale_root_count"] == 1
    assert data["screenshot_folder"]["analysis"]["visual_run_count"] == 1
    assert data["screenshot_folder"]["analysis"]["visual_suppressed_count"] == 4
    assert data["screenshot_folder"]["analysis"]["persistence"]["db_lock_retries"] == 3
    assert data["screenshot_folder"]["analysis"]["persistence"]["persistence_db_lock_failures"] == 1
    assert data["screenshot_folder"]["analysis"]["folder_image_count"] == 1
    assert data["screenshot_folder"]["analysis"]["ingested_count"] == 1
    assert data["screenshot_folder"]["analysis"]["remaining_to_ingest"] == 0
    assert data["screenshot_folder"]["analysis"]["processed_count"] == 0
    assert data["screenshot_folder"]["analysis"]["remaining_to_analyze"] == 1
    assert data["screenshot_folder"]["analysis"]["folder_remaining_to_analyze"] == 1
    assert data["screenshot_folder"]["analysis"]["analysis_status"]["failed"] == 1
    assert data["screenshot_folder"]["analysis"]["analysis_status"]["source_missing"] == 1
    assert data["screenshot_folder"]["analysis"]["analysis_status"]["stale_root"] == 1
    assert data["screenshot_folder"]["analysis"]["latest_failure"] == "provider unavailable"
    assert data["screenshot_folder"]["analysis"]["digest_count"] == 1
    assert data["screenshot_folder"]["analysis"]["latest_digest_at"] == "2026-06-30T09:30:00+00:00"
    assert data["screenshot_folder"]["auto_ingest_enabled"] is True
    assert data["screenshot_folder"]["auto_ingest_interval_min"] == settings.screenshot_folder_ingest_interval_min
    assert data["screenshot_folder"]["auto_ingest_limit"] == settings.screenshot_folder_ingest_limit
    assert data["screenshot_folder"]["control_env"]["path"] == "SERAPH_SCREENSHOT_FOLDER"
    assert data["screenshot_folder"]["control_env"]["auto_ingest_enabled"] == "SCREENSHOT_FOLDER_INGEST_ENABLED"
    assert data["screenshot_folder"]["exists"] is True
    assert data["screenshot_folder"]["readable"] is True
    assert data["screenshot_folder"]["scan_endpoint"] == "/api/observer/screenshot-folder/scan"
    assert "ingest_endpoint" not in data["screenshot_folder"]


@pytest.mark.asyncio
async def test_clear_stale_screenshot_folder_archives_only_incomplete_rows(client, async_db, tmp_path, monkeypatch):
    from sqlmodel import select

    from src.db.models import ScreenObservation

    screenshot_root = tmp_path / "screenshots"
    screenshot_root.mkdir()
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(screenshot_root))
    observed_at = datetime(2026, 6, 30, 9, 5, tzinfo=timezone.utc)

    def details(root: str, image_path: str, status: str) -> str:
        return json.dumps(
            [
                "capture_artifacts:"
                + json.dumps(
                    {
                        "provider": "screenshot_folder",
                        "screenshot_folder": root,
                        "image_path": image_path,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                "screenshot_analysis_status:"
                + json.dumps(
                    {
                        "status": status,
                        "reason": "image file not found" if status == "source_missing" else "test",
                        "recorded_at": observed_at.isoformat(),
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            ]
        )

    async with async_db() as db:
        db.add(
            ScreenObservation(
                id="succeeded-row",
                timestamp=observed_at,
                app_name="Screenshot Folder",
                window_title="analyzed.png",
                activity_type="screen",
                summary="Analyzed.",
                details_json=details(
                    str(screenshot_root),
                    str(screenshot_root / "deleted-after-analysis.png"),
                    "succeeded",
                ),
            )
        )
        db.add(
            ScreenObservation(
                id="missing-row",
                timestamp=observed_at,
                app_name="Screenshot Folder",
                window_title="missing.png",
                activity_type="screen",
                summary="Missing.",
                details_json=details(str(screenshot_root), str(screenshot_root / "missing.png"), "source_missing"),
            )
        )
        db.add(
            ScreenObservation(
                id="old-root-row",
                timestamp=observed_at,
                app_name="Screenshot Folder",
                window_title="old-root.png",
                activity_type="screen",
                summary="Old root.",
                details_json=details(
                    str(screenshot_root / "captures"),
                    str(screenshot_root / "captures" / "old-root.png"),
                    "pending",
                ),
            )
        )

    resp = await client.post("/api/settings/screen-analysis/screenshot-folder/clear-stale")

    assert resp.status_code == 200
    assert resp.json()["archived"] == 2
    assert resp.json()["source_missing"] == 1
    assert resp.json()["stale_root"] == 1
    async with async_db() as db:
        result = await db.execute(select(ScreenObservation).order_by(ScreenObservation.id))
        rows = {row.id: row for row in result.scalars().all()}
    assert rows["succeeded-row"].blocked is False
    assert rows["missing-row"].blocked is True
    assert rows["old-root-row"].blocked is True


@pytest.mark.asyncio
async def test_artifact_storage_exposes_latest_local_runtime_profile_proof(client, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    receipts = workspace / "local-runtime-profile-receipts"
    receipts.mkdir(parents=True)
    (receipts / "proof.json").write_text(
        json.dumps(
            {
                "schema_version": "seraph.local_runtime_profiles.proof.v1",
                "sha256": "proof-sha",
                "conclusion": {
                    "per_request_reasoning_control": "failed",
                    "safe_for_single_backend_profile_routing": False,
                    "notes": ["screenshot_fast emitted visible reasoning markers"],
                },
            }
        ),
        encoding="utf-8",
    )

    with (
        patch.object(settings, "workspace_dir", str(workspace)),
        patch.object(settings, "local_llm_api_base", "http://127.0.0.1:8000/v1"),
        patch.object(settings, "local_model", "openai/unsloth/gemma"),
    ):
        resp = await client.get("/api/settings/artifact-storage")

    assert resp.status_code == 200
    data = resp.json()
    proof = data["local_runtime"]["profile_proof"]
    assert data["local_runtime"]["gateway_configured"] is True
    assert data["local_runtime"]["model"] == "openai/unsloth/gemma"
    assert proof["status"] == "unsafe"
    assert proof["per_request_reasoning_control"] == "failed"
    assert proof["safe_for_single_backend_profile_routing"] is False
    assert proof["last_receipt_sha256"] == "proof-sha"
    assert "screenshot_fast emitted visible reasoning markers" in proof["notes"]
    assert "latest local runtime profile proof receipt hash did not verify" in proof["notes"]
    assert "latest local runtime profile proof receipt does not match the current profile contract" in proof["notes"]
    assert (
        "latest local runtime profile proof receipt does not match the configured local base URL"
        in proof["notes"]
    )
    assert "latest local runtime profile proof receipt does not match the configured local model" in proof["notes"]


@pytest.mark.asyncio
async def test_artifact_storage_defaults_to_seraph_owned_screenshot_folder(client, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    monkeypatch.delenv("SERAPH_SCREENSHOT_FOLDER", raising=False)
    with patch.object(settings, "workspace_dir", str(workspace)):
        resp = await client.get("/api/settings/artifact-storage")

    assert resp.status_code == 200
    data = resp.json()
    assert data["screenshot_folder"]["path"] == str(workspace / "artifacts" / "screenshot-folder")
    assert data["screenshot_folder"]["path_source"] == "default"
    assert "Framekeeper" not in data["screenshot_folder"]["path"]


@pytest.mark.asyncio
async def test_artifact_storage_reports_capture_store_usage_and_limits(client, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    shots = tmp_path / "shots"
    store_day = shots / ".seraph-daemon-captures" / "2026-11-17"
    store_day.mkdir(parents=True)
    (store_day / "cap-a.png").write_bytes(b"a" * 300)
    (store_day / "cap-b.jpg").write_bytes(b"b" * 200)
    (shots / "Screenshot.png").write_bytes(b"c" * 5_000)  # operator image: not in the store
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    monkeypatch.setattr(settings, "screen_capture_archive_dir", str(tmp_path / "archive"))
    monkeypatch.setattr(settings, "screen_capture_archive_max_mb", 10240)
    monkeypatch.setattr(settings, "screen_observation_retention_days", 90)
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(shots))
    (workspace / "screen-analysis-settings.json").write_text(
        json.dumps({"archive_retention_days": 30}), encoding="utf-8"
    )

    resp = await client.get("/api/settings/artifact-storage")

    assert resp.status_code == 200
    assert resp.json()["screenshot_folder"]["capture_store"] == {
        "bytes": 500,
        "file_count": 2,
        "max_mb": 10240,
        "retention_days": 30,
        "cap_scope": "per_store",
        "enforced_by": "backend",
        "limits_status": "ready",
    }


@pytest.mark.asyncio
async def test_unreadable_screen_analysis_settings_hide_capture_limits(client, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    monkeypatch.setattr(settings, "screen_capture_archive_dir", str(tmp_path / "archive"))
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(tmp_path / "shots"))
    (workspace / "screen-analysis-settings.json").write_text("{\"archive_max_mb\": 10", encoding="utf-8")

    screen = (await client.get("/api/settings/screen-analysis")).json()
    assert screen["settings_unreadable"] is True
    # Omitted, so the daemon keeps the last limits it received.
    assert "archive_max_mb" not in screen
    assert "archive_retention_days" not in screen

    storage = (await client.get("/api/settings/artifact-storage")).json()
    capture_store = storage["screenshot_folder"]["capture_store"]
    assert capture_store["limits_status"] == "settings_unreadable"
    assert capture_store["max_mb"] is None and capture_store["retention_days"] is None


@pytest.mark.asyncio
async def test_unreadable_screen_analysis_settings_are_never_replaced_by_default_limits(client, tmp_path, monkeypatch):
    """#1266: a save while the file is unreadable is refused unless it carries both limits."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    picked = tmp_path / "picked"
    picked.mkdir()
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    monkeypatch.setattr(settings, "screen_capture_archive_dir", str(tmp_path / "archive"))
    monkeypatch.delenv("SERAPH_SCREENSHOT_FOLDER", raising=False)
    path = workspace / "screen-analysis-settings.json"
    path.write_text("{\"archive_max_mb\": 10", encoding="utf-8")

    for body in ({"enabled": True}, {"archive_retention_days": 30}, {"archive_max_mb": 64}):
        refused = await client.put("/api/settings/screen-analysis", json=body)
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"]["code"] == "settings_unreadable"
    dialog = AsyncMock(return_value=str(picked))
    with patch("src.api.settings._choose_screenshot_folder_with_native_dialog", new=dialog):
        picker = await client.post("/api/settings/screen-analysis/screenshot-folder/pick")
    assert picker.status_code == 409 and picker.json()["detail"]["code"] == "settings_unreadable"
    dialog.assert_not_awaited()  # refused before the native dialog opens
    assert path.read_text(encoding="utf-8") == "{\"archive_max_mb\": 10"  # nothing persisted

    # Both limits re-entered explicitly: the file is replaced with them.
    accepted = await client.put("/api/settings/screen-analysis",
                                json={"enabled": True, "archive_retention_days": 30, "archive_max_mb": 64})
    assert accepted.status_code == 200, accepted.text
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert (stored["archive_retention_days"], stored["archive_max_mb"], stored["enabled"]) == (30, 64, True)
    assert "settings_unreadable" not in stored


@pytest.mark.asyncio
async def test_withdrawing_consent_on_unreadable_settings_never_invents_limits(client, tmp_path, monkeypatch):
    """#1266 review: disable always succeeds but stores only consent-off and a "limits unknown"
    marker, so the PUT guard, the limits reader and the cleanup stay closed until both limits
    are re-entered."""
    import os
    from datetime import datetime

    from src.observer.local_capture_upload import LOCAL_CAPTURE_UPLOAD_DIRNAME, capture_store_limits
    from src.scheduler.jobs.screen_cleanup import _cleanup_capture_uploads

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    shots = tmp_path / "shots"
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    monkeypatch.setattr(settings, "screen_capture_archive_dir", str(tmp_path / "archive"))
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(shots))
    monkeypatch.setenv("SERAPH_SCREEN_CAPTURE_ARCHIVE_DIR", str(tmp_path / "archive"))
    path = workspace / "screen-analysis-settings.json"
    path.write_text('{"archive_max_mb": 10, "archive_retention_days": 3', encoding="utf-8")
    ancient = datetime.now().timestamp() - 400 * 24 * 3600
    upload = shots / LOCAL_CAPTURE_UPLOAD_DIRNAME / "2025-01-01" / "cap-0.png"
    upload.parent.mkdir(parents=True, mode=0o700)
    shots.chmod(0o700)
    (shots / LOCAL_CAPTURE_UPLOAD_DIRNAME).chmod(0o700)
    upload.write_bytes(b"x" * 1024)
    os.utime(upload, (ancient, ancient))

    disabled = await client.post("/api/settings/screen-analysis/disable")
    assert disabled.status_code == 200, disabled.text
    body = disabled.json()
    assert body["enabled"] is False and body["settings_unreadable"] is True
    assert "archive_max_mb" not in body and "archive_retention_days" not in body
    assert json.loads(path.read_text(encoding="utf-8")) == {"enabled": False, "limits_unknown": True}
    assert capture_store_limits() is None

    enabled = await client.put("/api/settings/screen-analysis", json={"enabled": True})
    assert enabled.status_code == 409 and enabled.json()["detail"]["code"] == "settings_unreadable"
    result, max_mb, retention_days = await _cleanup_capture_uploads()
    assert (result.skipped_reason, max_mb, retention_days) == ("settings_unreadable", None, None)
    assert upload.exists()  # nothing pruned on unknown limits
    # Withdrawing again stays possible and still invents nothing.
    assert (await client.post("/api/settings/screen-analysis/disable")).status_code == 200
    assert json.loads(path.read_text(encoding="utf-8")) == {"enabled": False, "limits_unknown": True}

    accepted = await client.put("/api/settings/screen-analysis",
                                json={"enabled": True, "archive_retention_days": 30, "archive_max_mb": 64})
    assert accepted.status_code == 200, accepted.text
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert "limits_unknown" not in stored
    assert (stored["enabled"], stored["archive_retention_days"], stored["archive_max_mb"]) == (True, 30, 64)
    assert accepted.json()["settings_unreadable"] is False
    assert capture_store_limits() is not None


def test_screen_analysis_settings_write_drops_the_unreadable_flag_and_stages_under_a_declared_name(
        tmp_path, monkeypatch):
    """#1266/#1141: the read-time flag is never stored; a killed write's temp is a declared staging
    file, and the next write removes it; a symlinked settings path is replaced, not written through."""
    import os

    from src.observer import screen_analysis_settings as module
    from src.workspace.state_registry import canonical_workspace_registry

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    path = workspace / "screen-analysis-settings.json"
    module.write_screen_analysis_settings({"archive_max_mb": 64, "settings_unreadable": True})
    assert json.loads(path.read_text(encoding="utf-8")) == {"archive_max_mb": 64}

    dead_pid = 2 ** 22 + 1  # above every platform's pid limit: never a live process
    for name in (f".screen-analysis-settings.json.{dead_pid}.tmp",):
        (workspace / name).write_text("{}", encoding="utf-8")
    registry = canonical_workspace_registry(workspace)
    assert registry.classify_path(f".screen-analysis-settings.json.{dead_pid}.tmp").value == "cache"
    (workspace / ".screen-analysis-settings-abc123.tmp").write_text("{}", encoding="utf-8")  # old temp form
    module.write_screen_analysis_settings({"archive_max_mb": 128})
    assert sorted(os.listdir(workspace)) == ["screen-analysis-settings.json"]

    target = tmp_path / "outside.json"
    target.write_text("{}", encoding="utf-8")
    path.unlink()
    path.symlink_to(target)
    module.write_screen_analysis_settings({"archive_max_mb": 256})
    assert not path.is_symlink()
    assert json.loads(path.read_text(encoding="utf-8")) == {"archive_max_mb": 256}
    assert target.read_text(encoding="utf-8") == "{}"


@pytest.mark.asyncio
async def test_screen_analysis_settings_reject_capture_cap_below_one_capture(client, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    monkeypatch.setattr(settings, "screen_capture_archive_dir", str(tmp_path / "archive"))

    for too_small in (1, 7):
        response = await client.put("/api/settings/screen-analysis", json={"archive_max_mb": too_small})
        assert response.status_code == 422, response.text
    assert not (workspace / "screen-analysis-settings.json").exists()
    for allowed in (0, 8):
        response = await client.put("/api/settings/screen-analysis", json={"archive_max_mb": allowed})
        assert response.status_code == 200, response.text
        assert response.json()["archive_max_mb"] == allowed
    stored = json.loads((workspace / "screen-analysis-settings.json").read_text(encoding="utf-8"))
    assert stored["archive_max_mb"] == 8
    assert "settings_unreadable" not in stored


def test_screen_analysis_settings_write_is_atomic(tmp_path, monkeypatch):
    import os

    from src.observer import screen_analysis_settings as module

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    module.write_screen_analysis_settings({"archive_max_mb": 64})
    path = workspace / "screen-analysis-settings.json"
    assert oct(path.stat().st_mode & 0o777) == "0o600"

    def failing_replace(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(module.os, "replace", failing_replace)
    with pytest.raises(OSError):
        module.write_screen_analysis_settings({"archive_max_mb": 128})
    monkeypatch.undo()

    # The previous file is intact and no temp file is left behind.
    assert json.loads(path.read_text(encoding="utf-8")) == {"archive_max_mb": 64}
    assert sorted(os.listdir(workspace)) == ["screen-analysis-settings.json"]


@pytest.mark.asyncio
async def test_screen_analysis_settings_persist_and_drive_artifact_storage(client, tmp_path):
    with patch.object(settings, "workspace_dir", str(tmp_path / "workspace")):
        archive = tmp_path / "captures"
        screenshot_root = tmp_path / "screenshots"
        before = (await client.get("/api/settings/screen-analysis")).json()
        # ADR-035: OpenRouter is retired, so selecting it as the screenshot
        # provider is refused with the stable reason and nothing is saved.
        refused = await client.put(
            "/api/settings/screen-analysis",
            json={
                "enabled": True,
                "provider": "openrouter",
                "model": "openrouter/google/gemini-2.5-flash",
                "screenshot_folder": str(screenshot_root),
            },
        )
        assert refused.status_code == 422
        assert refused.json()["detail"]["code"] == "openrouter_retired"
        assert (await client.get("/api/settings/screen-analysis")).json() == before

        # #664: the legacy capture fields are no longer accepted, alone or
        # alongside valid fields, and a rejected request saves nothing.
        for legacy in (
            {"preserve_captures": True},
            {"archive_dir": str(archive)},
            {"min_seconds_between_captures": 60},
            {"max_daily_captures": 10},
            {"enabled": True, "preserve_captures": True, "screenshot_folder": str(screenshot_root)},
        ):
            rejected = await client.put("/api/settings/screen-analysis", json=legacy)
            assert rejected.status_code == 422, legacy
            assert (await client.get("/api/settings/screen-analysis")).json() == before

        resp = await client.put(
            "/api/settings/screen-analysis",
            json={
                "enabled": True,
                "screenshot_folder": str(screenshot_root),
            },
        )

        assert resp.status_code == 200
        data = resp.json()
        assert data["enabled"] is True
        assert data["provider"] == ""
        assert data["model"] == ""
        # Read-only compatibility projection: unchanged defaults, marked deprecated.
        assert data["preserve_captures"] is before["preserve_captures"]
        assert data["archive_dir"] == before["archive_dir"]
        assert data["archive_dir"] != str(archive)
        assert data["deprecated_compatibility_fields"] == [
            "preserve_captures",
            "archive_dir",
            "min_seconds_between_captures",
            "max_daily_captures",
        ]
        assert data["screenshot_folder"] == str(screenshot_root)
        assert "framekeeper_screenshot_folder" not in data
        assert "framekeeper_artifact_root" not in data
        assert data["max_daily_captures"] == 0
        stored = json.loads((tmp_path / "workspace" / "screen-analysis-settings.json").read_text(encoding="utf-8"))
        assert "deprecated_compatibility_fields" not in stored

        storage = (await client.get("/api/settings/artifact-storage")).json()
        assert storage["screen"]["analysis_enabled"] is True
        assert storage["screen"]["provider"] == ""
        assert storage["screen"]["model"] == ""
        assert "archive_dir" not in storage["screen"]
        assert "preservation_enabled" not in storage["screen"]
        assert storage["screenshot_folder"]["path"] == str(screenshot_root)
        assert storage["screenshot_folder"]["path_source"] == "screen-analysis-settings"

        cleared = await client.put(
            "/api/settings/screen-analysis",
            json={"screenshot_folder": ""},
        )
        assert cleared.status_code == 200
        assert "screenshot_folder" not in cleared.json()
        assert "framekeeper_screenshot_folder" not in cleared.json()
        assert "framekeeper_artifact_root" not in cleared.json()


@pytest.mark.asyncio
async def test_existing_settings_file_with_legacy_capture_fields_still_loads_and_round_trips(client, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    archive = tmp_path / "legacy-archive"
    legacy = {
        "preserve_captures": False,
        "archive_dir": str(archive),
        "min_seconds_between_captures": 120,
        "max_daily_captures": 40,
        "archive_retention_days": 30,
    }
    path = workspace / "screen-analysis-settings.json"
    path.write_text(json.dumps(legacy), encoding="utf-8")
    with patch.object(settings, "workspace_dir", str(workspace)):
        loaded = (await client.get("/api/settings/screen-analysis")).json()
        assert loaded["settings_unreadable"] is False
        assert loaded["preserve_captures"] is False
        assert loaded["archive_dir"] == str(archive.resolve())
        assert loaded["min_seconds_between_captures"] == 120
        assert loaded["max_daily_captures"] == 40
        assert loaded["archive_retention_days"] == 30
        assert "max_daily_captures" in loaded["deprecated_compatibility_fields"]

        # Saving another field keeps the stored legacy values unchanged.
        saved = await client.put("/api/settings/screen-analysis", json={"enabled": False})
        assert saved.status_code == 200, saved.text
        stored = json.loads(path.read_text(encoding="utf-8"))
        assert stored["enabled"] is False
        assert stored["preserve_captures"] is False
        assert stored["archive_dir"] == str(archive.resolve())
        assert stored["min_seconds_between_captures"] == 120
        assert stored["max_daily_captures"] == 40
        assert "deprecated_compatibility_fields" not in stored


@pytest.mark.asyncio
async def test_screenshot_folder_picker_persists_native_selection(client, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    screenshot_root = tmp_path / "picked-screenshots"
    screenshot_root.mkdir()
    monkeypatch.delenv("SERAPH_SCREENSHOT_FOLDER", raising=False)
    with (
        patch.object(settings, "workspace_dir", str(workspace)),
        patch("src.api.settings._choose_screenshot_folder_with_native_dialog", new=AsyncMock(return_value=str(screenshot_root))),
    ):
        resp = await client.post("/api/settings/screen-analysis/screenshot-folder/pick")

    assert resp.status_code == 200
    data = resp.json()
    assert data["screenshot_folder"] == str(screenshot_root.resolve())
    assert data["screenshot_folder_source"] == "screen-analysis-settings"

    saved = json.loads((workspace / "screen-analysis-settings.json").read_text(encoding="utf-8"))
    assert saved["screenshot_folder"] == str(screenshot_root.resolve())


@pytest.mark.asyncio
async def test_screenshot_folder_picker_refuses_env_locked_folder(client, tmp_path, monkeypatch):
    screenshot_root = tmp_path / "env-screenshots"
    screenshot_root.mkdir()
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(screenshot_root))
    resp = await client.post("/api/settings/screen-analysis/screenshot-folder/pick")

    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_screen_analysis_settings_reject_public_legacy_framekeeper_artifact_root(client, tmp_path):
    with patch.object(settings, "workspace_dir", str(tmp_path / "workspace")):
        framekeeper_root = tmp_path / "legacy-framekeeper"
        resp = await client.put(
            "/api/settings/screen-analysis",
            json={"framekeeper_artifact_root": str(framekeeper_root)},
        )

        assert resp.status_code == 422


@pytest.mark.asyncio
async def test_screen_analysis_settings_reject_public_legacy_framekeeper_screenshot_folder(client, tmp_path):
    with patch.object(settings, "workspace_dir", str(tmp_path / "workspace")):
        framekeeper_root = tmp_path / "legacy-framekeeper"
        resp = await client.put(
            "/api/settings/screen-analysis",
            json={"framekeeper_screenshot_folder": str(framekeeper_root)},
        )

        assert resp.status_code == 422


@pytest.mark.asyncio
async def test_screen_analysis_settings_ignores_legacy_framekeeper_local_file_keys(client, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    screenshot_root = tmp_path / "legacy-screenshots"
    (workspace / "screen-analysis-settings.json").write_text(
        json.dumps({"framekeeper_artifact_root": str(screenshot_root)}),
        encoding="utf-8",
    )

    with patch.object(settings, "workspace_dir", str(workspace)):
        resp = await client.get("/api/settings/screen-analysis")

    assert resp.status_code == 200
    data = resp.json()
    assert "screenshot_folder" not in data
    assert "framekeeper_screenshot_folder" not in data
    assert "framekeeper_artifact_root" not in data


@pytest.mark.asyncio
async def test_artifact_storage_ignores_legacy_framekeeper_env_keys(client, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    legacy_root = tmp_path / "legacy-screenshots"
    monkeypatch.delenv("SERAPH_SCREENSHOT_FOLDER", raising=False)
    monkeypatch.setenv("SERAPH_FRAMEKEEPER_SCREENSHOT_FOLDER", str(legacy_root))
    monkeypatch.setenv("SERAPH_FRAMEKEEPER_ARTIFACT_ROOT", str(legacy_root))

    with patch.object(settings, "workspace_dir", str(workspace)):
        resp = await client.get("/api/settings/artifact-storage")

    assert resp.status_code == 200
    data = resp.json()
    assert data["screenshot_folder"]["path"] == str(workspace / "artifacts" / "screenshot-folder")
    assert data["screenshot_folder"]["path_source"] == "default"


@pytest.mark.asyncio
async def test_screen_analysis_settings_reject_relative_screenshot_folder(client, tmp_path):
    with patch.object(settings, "workspace_dir", str(tmp_path / "workspace")):
        resp = await client.put(
            "/api/settings/screen-analysis",
            json={"screenshot_folder": "relative/screenshots"},
        )

        assert resp.status_code == 422
        assert "absolute path" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_screen_analysis_settings_reject_broad_screenshot_folder(client, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with (
        patch.object(settings, "workspace_dir", str(workspace)),
        patch("src.observer.screenshot_folder_source.settings.workspace_dir", str(workspace)),
    ):
        resp = await client.put(
            "/api/settings/screen-analysis",
            json={"screenshot_folder": str(workspace)},
        )

        assert resp.status_code == 422
        assert "dedicated image directory" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_screen_analysis_settings_persist_budget_controls(client, tmp_path):
    with patch.object(settings, "workspace_dir", str(tmp_path / "workspace")):
        resp = await client.put(
            "/api/settings/screen-analysis",
            json={
                "archive_retention_days": 180,
                "archive_max_mb": 1024,
            },
        )
        # #664: capture cadence is not Seraph's to set; the request is refused
        # whole and the stored limits above stay as they were.
        legacy = await client.put(
            "/api/settings/screen-analysis",
            json={"min_seconds_between_captures": 45, "max_daily_captures": 200, "archive_max_mb": 2048},
        )
        after = (await client.get("/api/settings/screen-analysis")).json()

    assert resp.status_code == 200
    data = resp.json()
    assert data["min_seconds_between_captures"] == 0
    assert data["max_daily_captures"] == 0
    assert data["archive_retention_days"] == 180
    assert data["archive_max_mb"] == 1024
    assert legacy.status_code == 422
    assert after["archive_max_mb"] == 1024
    assert after["min_seconds_between_captures"] == 0


@pytest.mark.asyncio
async def test_screen_analysis_settings_reject_negative_budget(client, tmp_path):
    with patch.object(settings, "workspace_dir", str(tmp_path / "workspace")):
        resp = await client.put(
            "/api/settings/screen-analysis",
            json={"archive_max_mb": -1},
        )

    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_screen_analysis_settings_reject_invalid_provider(client, tmp_path):
    with patch.object(settings, "workspace_dir", str(tmp_path / "workspace")):
        resp = await client.put(
            "/api/settings/screen-analysis",
            json={"provider": "not-real"},
        )

    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_screen_analysis_settings_reject_unqualified_model(client, tmp_path):
    with patch.object(settings, "workspace_dir", str(tmp_path / "workspace")):
        resp = await client.put(
            "/api/settings/screen-analysis",
            json={"model": "local/gemma-vision"},
        )

    assert resp.status_code == 422
    assert "OpenRouter-qualified" in resp.json()["detail"]


def test_screen_artifact_summary_skips_files_deleted_during_stat(tmp_path, monkeypatch):
    image = tmp_path / "capture.png"
    image.write_bytes(b"not-really-a-png")
    original_stat = type(image).stat

    def flaky_stat(path, *args, **kwargs):
        if path == image:
            raise FileNotFoundError(str(path))
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(type(image), "is_file", lambda path: path == image)
    monkeypatch.setattr(type(image), "stat", flaky_stat)

    assert _screen_artifact_summary(tmp_path) == {"artifact_count": 0, "last_artifact_at": None}


@pytest.mark.asyncio
async def test_manual_report_endpoint_returns_safe_preview(client):
    with patch(
        "src.scheduler.jobs.end_of_day_goal_report.run_manual_end_of_day_goal_report",
        new=AsyncMock(
            return_value={
                "status": "ok",
                "action": "manual-preview",
                "report": {"date": "2026-06-20", "body": "Preview body"},
                "email": {"status": "preview_only", "reason": "manual_preview", "recipient_hash": None},
                "receipt": {"receipt_sha256": "abc123", "status": "succeeded"},
            }
        ),
    ) as manual:
        resp = await client.post("/api/settings/end-of-day-report/manual", json={"send_email": False})

    assert resp.status_code == 200
    data = resp.json()
    assert data["action"] == "manual-preview"
    assert data["email"]["status"] == "preview_only"
    manual.assert_awaited_once()


@pytest.mark.asyncio
async def test_test_email_endpoint_returns_safe_status(client):
    with patch(
        "src.scheduler.jobs.end_of_day_goal_report.send_end_of_day_report_test_email",
        new=AsyncMock(
            return_value={
                "status": "blocked",
                "reason": "recipient_not_allowlisted",
                "recipient_hash": "hash123",
                "receipt": {"receipt_sha256": "def456", "status": "blocked"},
            }
        ),
    ):
        resp = await client.post("/api/settings/end-of-day-report/test-email")

    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "blocked"
    assert data["recipient_hash"] == "hash123"
    assert "user@example" not in str(data)


@pytest.mark.asyncio
async def test_background_inference_toggles_round_trip_through_settings(client, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))

    initial = await client.get("/api/settings/background-inference")
    assert initial.status_code == 200
    jobs = {job["job_id"]: job for job in initial.json()["jobs"]}
    assert jobs["strategist_tick"]["enabled"] is True
    assert jobs["strategist_tick"]["approx_calls_per_day"] > 0

    saved = await client.put("/api/settings/background-inference", json={"jobs": {"strategist_tick": False}})
    assert saved.status_code == 200
    jobs = {job["job_id"]: job for job in saved.json()["jobs"]}
    assert jobs["strategist_tick"]["enabled"] is False
    assert jobs["daily_briefing"]["enabled"] is True

    rejected = await client.put("/api/settings/background-inference", json={"jobs": {"unknown_job": False}})
    assert rejected.status_code == 422
    not_bool = await client.put("/api/settings/background-inference", json={"jobs": {"daily_briefing": "no"}})
    assert not_bool.status_code == 422


@pytest.mark.asyncio
async def test_unreadable_background_toggles_require_confirmed_full_replacement(client, tmp_path, monkeypatch):
    from src.scheduler.background_inference import BACKGROUND_INFERENCE_JOBS, background_inference_settings_path

    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    background_inference_settings_path().write_text("{broken", encoding="utf-8")
    status = (await client.get("/api/settings/background-inference")).json()
    assert status["error_code"] == "background_inference_settings_unreadable"
    assert not any(job["enabled"] for job in status["jobs"])

    # One toggle must not silently rebuild the other jobs from defaults.
    partial = await client.put("/api/settings/background-inference", json={"jobs": {"strategist_tick": False}})
    assert partial.status_code == 409
    assert partial.json()["detail"]["code"] == "background_inference_settings_unreadable"
    assert background_inference_settings_path().read_text(encoding="utf-8") == "{broken"
    incomplete = await client.put("/api/settings/background-inference",
        json={"jobs": {"strategist_tick": False}, "replace_unreadable": True})
    assert incomplete.status_code == 422

    choice = {job.job_id: job.job_id == "daily_briefing" for job in BACKGROUND_INFERENCE_JOBS}
    replaced = await client.put("/api/settings/background-inference", json={"jobs": choice, "replace_unreadable": True})
    assert replaced.status_code == 200
    body = replaced.json()
    assert body["error_code"] is None
    assert {job["job_id"]: job["enabled"] for job in body["jobs"]} == choice
