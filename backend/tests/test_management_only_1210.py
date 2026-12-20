"""#1210 (A3.3-7, #1026 D3): without the reviewed Cordis runtime Seraph boots management-only.

Covers the launcher's decision (``manage.sh`` functions, sourced with stubs),
what a management-only backend serves and refuses, what it starts, and the
operator text. No Node, provider, network or real stack is used.
"""
from __future__ import annotations

from pathlib import Path
import shlex
import sys

import pytest

from config.settings import settings
from src.runtime_plugins import interfaces
from src.runtime_plugins.bridge import BUILD_REASONS, NODE_REASONS, NPM_REASONS, cordis_host, cordis_recovery
from src.runtime_plugins.interfaces import interface_gate, route_domain
from src.runtime_plugins.management_only import (RECOVERY_ACTION, SETTINGS_WORK_ROUTES, UNKNOWN_CAUSE,
                                                 management_only_cause, management_only_reason,
                                                 management_only_recovery, management_only_status)
from src.runtime_plugins.ownership import HTTP_DOMAIN, SETTINGS_DOMAIN, WEBSOCKET_DOMAIN
from tests.test_interface_domains_1208 import _detail, _interface_block, _seed, _set_row
from tests.test_local_no_login import HOST, ORIGIN, _enable_local_mode, _make_local_sync_client
from tests.test_native_host_1138 import POSIX_ONLY, _env_file, _manage

CAUSE = "node_missing"
REASON = "management_only_node_missing"

# Every settings-domain route that reads or changes configuration, so it answers management-only.
SETTINGS_CONFIGURATION_ROUTES = {
    ("GET", "/api/user/onboarding/progress"), ("PUT", "/api/user/onboarding/progress"),
    ("POST", "/api/user/onboarding/result/{task_id}/open"), ("GET", "/api/user/profile"),
    ("PUT", "/api/user/profile/tone"),
    ("POST", "/api/user/onboarding/skip"), ("POST", "/api/user/onboarding/restart"),
    ("GET", "/api/settings/model-fabric"), ("PUT", "/api/settings/model-fabric"),
    ("GET", "/api/settings/model-fabric/accounting"), ("POST", "/api/settings/model-fabric/accounting/settle"),
    ("POST", "/api/settings/model-fabric/near-tee/catalog-check"),
    ("POST", "/api/settings/model-fabric/own-server/check"),
    ("GET", "/api/settings/model-fabric/near-tee/embedding-reindex"),
    ("POST", "/api/settings/model-fabric/near-tee/embedding-reindex/cancel"),
    ("GET", "/api/settings/interruption-mode"), ("PUT", "/api/settings/interruption-mode"),
    ("GET", "/api/settings/screen-analysis"), ("PUT", "/api/settings/screen-analysis"),
    ("POST", "/api/settings/screen-analysis/screenshot-folder/pick"),
    ("POST", "/api/settings/screen-analysis/screenshot-folder/clear-stale"),
    ("GET", "/api/settings/artifact-storage"),
    ("GET", "/api/settings/repo-sandbox"), ("PUT", "/api/settings/repo-sandbox"),
    ("GET", "/api/settings/background-inference"), ("PUT", "/api/settings/background-inference"),
    ("GET", "/api/settings/agent-network-allowlist"), ("PUT", "/api/settings/agent-network-allowlist"),
    ("GET", "/api/settings/tool-policy-mode"), ("PUT", "/api/settings/tool-policy-mode"),
    ("GET", "/api/settings/approval-mode"), ("PUT", "/api/settings/approval-mode"),
    ("GET", "/api/settings/mcp-policy-mode"), ("PUT", "/api/settings/mcp-policy-mode"),
    ("GET", "/api/vault/keys"), ("DELETE", "/api/vault/keys/{key}"),
}


# ------------------------------------------------------------------ cause and text

@pytest.mark.parametrize(("value", "cause"), [
    ("", None), ("  ", None), ("node_missing", "node_missing"), (" runtime_build_stale ", "runtime_build_stale"),
    # A value the launcher never writes still restricts the boot; it never opens it.
    ("true", "true"), ("Node Missing!", UNKNOWN_CAUSE), ("x" * 65, UNKNOWN_CAUSE)])
def test_the_launcher_value_only_ever_restricts_the_boot(monkeypatch, value, cause):
    monkeypatch.setattr(settings, "seraph_management_only", value)
    assert management_only_cause() == cause


@pytest.mark.parametrize("host_mode", ["", "native"])
def test_the_operator_text_names_the_cause_and_fix_and_fits_the_cockpit_banner(monkeypatch, host_mode):
    monkeypatch.setattr(settings, "seraph_host_mode", host_mode)
    for cause in sorted({*NODE_REASONS, *NPM_REASONS, *BUILD_REASONS, "build_dependencies_missing", UNKNOWN_CAUSE}):
        text = management_only_recovery(management_only_reason(cause))
        assert cause in text and "management-only" in text and "Fix: " in text
        # Only this launcher's commands; `up` alone leaves the running backend as it is.
        assert ("-e prod host down" in text) is (host_mode == "native"), text
        assert ("-e dev local down and ./manage.sh -e dev local up" in text) is (host_mode != "native"), text
        assert "Docker" not in text
        assert ("npm ci --prefix runtime/cordis" in text) is (
            cause in NODE_REASONS | NPM_REASONS | {"build_dependencies_missing", "package_pin_mismatch"})
        if host_mode != "native":
            # `cordis build` reads no env file; for the other reasons `local up` builds with the configured Node.
            assert ("cordis build (npm 11.8.0; add --node" in text) is (cause in BUILD_REASONS), text
        # Settings, Diagnostics shows the plain host text under the same bound.
        assert len(cordis_recovery("blocked", cause)) <= 600
        assert len(text) <= 600, (cause, len(text))  # the cockpit drops a longer recovery text


def test_a_fresh_checkout_is_told_to_install_the_dependencies_first(tmp_path):
    from src.runtime_plugins.composition import CompositionBlocked, _reviewed_package
    root = (tmp_path / "cordis").resolve()
    root.mkdir(mode=0o755)  # neither dist nor node_modules
    with pytest.raises(CompositionBlocked) as missing:
        _reviewed_package(Path("/opt/node"), "24.13.1", root)
    assert missing.value.reason == "build_dependencies_missing"


# ------------------------------------------------------------------ routes

def test_every_settings_route_is_classified_as_configuration_or_work():
    from tests.support.application import serving_app
    found = {(method, route.path) for route in serving_app().routes for method in (getattr(route, "methods", None) or ())
             if method != "HEAD" and route_domain(route.path) == SETTINGS_DOMAIN}
    assert not SETTINGS_WORK_ROUTES & SETTINGS_CONFIGURATION_ROUTES
    assert found == SETTINGS_WORK_ROUTES | SETTINGS_CONFIGURATION_ROUTES


@pytest.mark.asyncio
async def test_management_and_settings_answer_and_agent_work_is_the_typed_503(client, db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))  # turning screen analysis off writes a file here
    await _seed(db)
    await interface_gate.attach(cordis_host, bundles=None, management_only=CAUSE)
    # The Work menu's read-only task-type list (#1368) is cockpit work too, not management.
    for path in ("/api/tools", "/api/goals", "/api/work-board/task-types"):
        assert _detail(await client.get(path)) == {
            "code": REASON, "automatic_retry": False, "recovery_action": RECOVERY_ACTION, "domain": HTTP_DOMAIN,
            "state": "blocked", "recovery": management_only_recovery(REASON)}
    assert _detail(await client.get("/ws/chat"))["code"] == REASON
    for method, path in sorted(SETTINGS_WORK_ROUTES):
        detail = _detail(await client.request(method, path, json={}))
        assert (detail["code"], detail["domain"]) == (REASON, SETTINGS_DOMAIN), path
    for path in ("/health", "/api/runtime/status", "/api/settings/artifact-storage", "/api/settings/model-fabric",
                 "/api/settings/approval-mode", "/api/vault/keys"):
        assert (await client.get(path)).status_code == 200, path
    # Sign-in, composition repair and consent withdrawal reach their own handlers, never the gate.
    for method, path in (("GET", "/api/auth/session"), ("GET", "/api/runtime/composition/domains"),
                         ("POST", "/api/telegram/revoke"), ("POST", "/api/settings/screen-analysis/disable")):
        assert not _interface_block(await client.request(method, path)), path
    status = (await client.get("/api/runtime/status")).json()
    assert status["management_only"] == {"active": True, "reason": REASON, "recovery_action": RECOVERY_ACTION,
                                         "recovery": management_only_recovery(REASON)}
    for loop in ("chat_runtime", "guardian_runtime", "board_worker_runtime"):
        assert (status[loop]["loop"], status[loop]["reason"]) == ("blocked", REASON), loop


@pytest.mark.asyncio
async def test_no_owner_row_or_refresh_reopens_a_management_only_boot(client, db):
    await _seed(db)
    # Legacy owners serve in a full boot; this one is not the legacy composition (D3).
    await interface_gate.attach(cordis_host, bundles=None, management_only=CAUSE, audit=False)
    for values in ({"epoch": 2}, {"state": "draining"}, {"state": "ready", "epoch": 3}):
        for domain in (HTTP_DOMAIN, WEBSOCKET_DOMAIN):
            await _set_row(domain, **values)
        await interface_gate.refresh()
        for domain in (HTTP_DOMAIN, WEBSOCKET_DOMAIN):
            assert interface_gate.check(domain).reason == REASON
    # The next full boot serves them again.
    interface_gate.detach()
    assert management_only_status()["active"] is False
    await interface_gate.attach(cordis_host, bundles=None, audit=False)
    assert (await client.get("/api/tools")).status_code == 200


# ------------------------------------------------------------------ the boot

def test_a_management_only_boot_starts_no_agent_service_and_leaves_nothing_behind(monkeypatch):
    from unittest.mock import AsyncMock
    from starlette.websockets import WebSocketDisconnect
    import src.runtime_plugins.application as app_module
    from src.runtime_plugins.adapters import adapter_gate
    from src.runtime_plugins.lifecycle import runtime_lifecycle
    from src.runtime_plugins.mail_seam import mail_seam
    from src.workspace.production import runtime_workspace_owner_held

    _enable_local_mode(monkeypatch)
    monkeypatch.setattr(settings, "seraph_management_only", CAUSE)
    started = AsyncMock(side_effect=AssertionError("a management-only boot started this"))
    for owner, name in ((cordis_host, "start"), (runtime_lifecycle, "start"), (adapter_gate, "attach"),
                        (mail_seam, "attach")):
        monkeypatch.setattr(owner, name, started)

    def full_services(app):
        raise AssertionError("the full composition was entered")

    monkeypatch.setattr(app_module, "_full_services", full_services)
    removed = AsyncMock(return_value=0)
    monkeypatch.setattr("src.integrations.disconnected_reads.remove_stored_reads", removed)
    client, stack, _factory = _make_local_sync_client(monkeypatch)
    try:
        assert runtime_workspace_owner_held()  # in development too: a second start on the workspace is refused
        app_module.init_scheduler.assert_called_once_with(retention_only=True)
        removed.assert_awaited_once_with()  # what disconnected accounts left goes without Node too
        assert client.get("/api/auth/session").status_code == 200
        assert client.get("/api/settings/approval-mode").status_code == 200
        assert client.get("/api/goals").json()["detail"]["code"] == REASON
        with client.websocket_connect("/ws/chat", headers={"origin": ORIGIN, "host": HOST}) as socket:
            with pytest.raises(WebSocketDisconnect) as closed:
                socket.receive_text()
        assert (closed.value.code, closed.value.reason) == (1013, "interface_blocked")
        status = client.get("/api/runtime/status").json()
        assert status["management_only"]["reason"] == REASON
        assert (cordis_host.state, cordis_host.reason) == ("blocked", CAUSE)
        # Everything that never starts in this boot says so, not that it is still starting.
        assert {(item["state"], item["reason"]) for item in status["adapter_runtime"]["adapters"]} == {("inactive", REASON)}
        assert (mail_seam.status()["state"], mail_seam.status()["reason"]) == ("blocked", REASON)
        assert status["scheduler_runtime"]["reason"] == status["dispatch_runtime"]["reason"] == REASON
    finally:
        stack.close()
    started.assert_not_called()
    assert not runtime_workspace_owner_held()
    assert (cordis_host.state, cordis_host.reason) == ("stopped", "not_started")
    assert interface_gate.management_only is None and interface_gate.attached is False
    assert management_only_status()["active"] is False


def test_a_ledger_check_still_running_at_the_stop_ends_before_the_lease_is_released(monkeypatch):
    """The application's shutdown, which the managed worker runs too, waits for the off-lock ledger pass (#1095)."""
    import asyncio
    import threading
    from types import SimpleNamespace
    import src.runtime_plugins.application as app_module
    from src.workflows.inference_ledger import start_due_full_pass
    from src.workspace.production import runtime_workspace_owner_held

    _enable_local_mode(monkeypatch)
    monkeypatch.setattr(settings, "seraph_management_only", CAUSE)
    stopping, held_at_end = threading.Event(), []
    join = app_module.join_tracked_threads

    def observed(**options):
        stopping.set()  # only the join lets the pass go on: without one it never ends
        return join(**options)

    monkeypatch.setattr(app_module, "join_tracked_threads", observed)

    async def ledger_pass():
        await asyncio.to_thread(stopping.wait)
        held_at_end.append(runtime_workspace_owner_held())

    _client, stack, _factory = _make_local_sync_client(monkeypatch)
    try:
        start_due_full_pass(SimpleNamespace(host_root="fixture-1210"),
                            SimpleNamespace(deployment_id="fixture-1210", revision=1), ledger_pass)
        stack.close()
        assert held_at_end == [True] and not runtime_workspace_owner_held()
    finally:
        stopping.set()
        stack.close()


@pytest.mark.asyncio
async def test_the_retention_only_scheduler_registers_exactly_the_retention_jobs(monkeypatch):
    from src.runtime_plugins.lifecycle import RETENTION_JOBS
    from src.scheduler.engine import init_scheduler, shutdown_scheduler
    from tests.support.composition import set_scheduler_default
    set_scheduler_default(monkeypatch, True)
    scheduler = init_scheduler(retention_only=True)
    try:
        assert {job.id for job in scheduler.get_jobs()} == RETENTION_JOBS
    finally:
        shutdown_scheduler()


# ------------------------------------------------------------------ manage.sh

def _launch(tmp_path: Path, body: str, *, receipt: str = "", code: int = 1, env: str = "dev", env_file=None):
    """``_manage`` with a stubbed ``cordis status`` receipt and every path in ``tmp_path``."""
    (tmp_path / "pids").mkdir(exist_ok=True)
    (tmp_path / "run-logs").mkdir(exist_ok=True)
    quoted = {name: shlex.quote(str(tmp_path / "pids" / name)) for name in ("local-mo", "host-mo", "local.pid")}
    return _manage(tmp_path, "\n".join((
        f"LOCAL_MANAGEMENT_ONLY_FILE={quoted['local-mo']}", f"HOST_MANAGEMENT_ONLY_FILE={quoted['host-mo']}",
        f"LOCAL_BACKEND_PID_FILE={quoted['local.pid']}",
        f"LOCAL_BACKEND_LOG_FILE={shlex.quote(str(tmp_path / 'run-logs' / 'local.log'))}",
        *(() if env_file else ("ENV_FILE=.env.dev",)),
        "LOCAL_BACKEND_PORT=8123 LOCAL_FRONTEND_PORT=3123",
        f"LOCAL_WORKSPACE_DIR={shlex.quote(str(tmp_path / 'ws'))}",
        "unset CORDIS_NODE_PATH; CORDIS_NODE_PATH=/opt/reviewed/node",
        f"cordis_cli() {{ [ \"$1\" = build ] && {{ echo build-called >&2; return 1; }}; "
        f"printf '%s\\n' {shlex.quote(receipt)}; return {code}; }}",
        body)), env=env, env_file=env_file)


def _receipt(reason: str) -> str:
    return f'{{"state": "blocked", "runtime_role": "lifecycle_host", "reason": "{reason}"}}'


# (receipt, exit code, the management-only reason the backend gets)
CHECKS = [(_receipt("node_missing"), 1, "node_missing"), (_receipt("node_unsupported"), 1, "node_unsupported"),
          (_receipt("runtime_package_missing"), 1, "runtime_package_missing"),
          (_receipt("build_dependencies_missing"), 1, "build_dependencies_missing"),
          # Present but slow, or a check that could not run: the managed entry checks again and waits.
          (_receipt("node_probe_unresponsive"), 1, ""), ("", 1, ""),
          ('{"state": "available", "reason": null}', 0, "")]


@POSIX_ONLY
@pytest.mark.parametrize(("receipt", "code", "reason"), CHECKS)
def test_local_up_decides_management_only_from_the_typed_check(tmp_path, receipt, code, reason):
    result = _launch(tmp_path, "MANAGEMENT_ONLY_REASON=stale\nprepare_local_cordis\n"
                     "echo \"decided=[$MANAGEMENT_ONLY_REASON]\"", receipt=receipt, code=code)
    assert result.returncode == 0, result.stderr
    assert f"decided=[{reason}]" in result.stdout
    assert ("Seraph starts management-only" in result.stderr) is bool(reason)
    assert ("Fix: " in result.stderr) is bool(code)


@POSIX_ONLY
@pytest.mark.parametrize(("receipt", "code", "reason"), CHECKS)
def test_the_native_host_decides_the_same_and_the_env_file_never_does(tmp_path, receipt, code, reason):
    env_file = _env_file(tmp_path, tmp_path / "ws", SERAPH_MANAGEMENT_ONLY="from_env_file")
    result = _launch(tmp_path, "host_check_cordis\nhost_backend_env\n"
                     f"host_exec {shlex.quote(sys.executable)} -c "
                     "'import os; print(\"env=[\" + os.environ[\"SERAPH_MANAGEMENT_ONLY\"] + \"]\")'",
                     receipt=receipt, code=code, env="prod", env_file=env_file)
    assert result.returncode == 0, result.stderr
    assert f"env=[{reason}]" in result.stdout
    assert "build-called" not in result.stderr  # only `host build` builds
    assert ("Seraph starts management-only" in result.stderr) is bool(reason)
    marker = tmp_path / "pids" / "host-mo"
    assert (marker.read_text().strip() if marker.exists() else "") == reason


_STACK = """
start_local_backend() { echo backend-started; record_management_only "$LOCAL_MANAGEMENT_ONLY_FILE"; }
verify_local_stack_ready() { return 0; }
start_daemon() { echo daemon-started; }
stop_pid() { echo "stopped $2"; }
stop_port_listeners() { return 0; }
DAEMON_ENABLED=true
"""


@POSIX_ONLY
def test_a_missing_node_keeps_the_backend_up_when_the_cockpit_dev_server_cannot_start(tmp_path):
    result = _launch(tmp_path, _STACK + "start_local_frontend() { return 1; }\nlocal_up", receipt=_receipt("node_missing"))
    assert result.returncode == 0, result.stderr
    assert "backend-started" in result.stdout and "stopped" not in result.stdout
    assert "daemon-started" not in result.stdout
    assert "management-only backend keeps running" in result.stderr
    # With Node there, a frontend that cannot start still fails as before.
    for receipt, code in (('{"state": "available", "reason": null}', 0), (_receipt("runtime_build_stale"), 1)):
        other = _launch(tmp_path, _STACK + "start_local_frontend() { return 1; }\nlocal_up", receipt=receipt, code=code)
        assert other.returncode == 1 and "stopped Local backend" in other.stdout


@POSIX_ONLY
@pytest.mark.parametrize("on_path", [False, True])
def test_the_cockpit_dev_server_uses_the_configured_node_when_path_has_none(tmp_path, on_path):
    node = tmp_path / "node-dir" / "node"
    node.parent.mkdir()
    node.write_text("#!/bin/sh\n")
    node.chmod(0o755)
    log = tmp_path / "run-logs" / "frontend.log"
    result = _launch(tmp_path, "\n".join((
        f"LOCAL_FRONTEND_LOG_FILE={shlex.quote(str(log))}",
        f"LOCAL_FRONTEND_PID_FILE={shlex.quote(str(tmp_path / 'pids' / 'frontend.pid'))}",
        f"CORDIS_NODE_PATH={shlex.quote(str(node))}",
        f"command() {{ return {0 if on_path else 1}; }}",
        "require_free_port() { :; }", "disown() { :; }", "nohup() { echo \"path=$PATH\"; }", "wait_for_pid_and_port() { wait; }",
        "start_local_frontend")))
    assert result.returncode == 0, result.stderr
    assert log.read_text().startswith("path=")
    assert log.read_text().startswith(f"path={node.parent}:") is not on_path


@POSIX_ONLY
def test_management_only_starts_no_screen_daemon_and_status_says_so_until_a_full_start(tmp_path):
    up = _STACK + "start_local_frontend() { return 0; }\nlocal_up\nprint_management_only_status \"$LOCAL_MANAGEMENT_ONLY_FILE\""
    limited = _launch(tmp_path, up, receipt=_receipt("node_missing"))
    assert limited.returncode == 0, limited.stderr
    assert "daemon-started" not in limited.stdout
    assert "Mode: management-only (node_missing)" in limited.stdout
    full = _launch(tmp_path, up, receipt='{"state": "available", "reason": null}', code=0)
    assert "daemon-started" in full.stdout and "Mode: management-only" not in full.stdout


@POSIX_ONLY
def test_a_running_backend_keeps_the_mode_it_started_in(tmp_path):
    result = _launch(tmp_path, "python3() { return 0; }\nlocal_backend_is_running() { return 0; }\n"
                     "echo 1 >\"$LOCAL_BACKEND_PID_FILE\"\nMANAGEMENT_ONLY_REASON=node_missing\nstart_local_backend\n"
                     "echo \"mode=[$MANAGEMENT_ONLY_REASON]\"")
    assert result.returncode == 0, result.stderr
    assert "mode=[]" in result.stdout and "keeps the mode it started in (full)" in result.stderr


@POSIX_ONLY
@pytest.mark.parametrize("failed", [False, True])
def test_local_down_keeps_its_exit_code_and_the_mode_of_a_backend_that_survived(tmp_path, failed):
    (tmp_path / "pids").mkdir()
    marker = tmp_path / "pids" / "local-mo"
    marker.write_text("node_missing\n")
    result = _launch(tmp_path, "stop_daemon() { :; }\nstop_pid() { :; }\n"
                     f"stop_port_listeners() {{ return {int(failed)}; }}\nlocal_down")
    assert result.returncode == int(failed), result.stderr
    assert marker.exists() is failed


def test_compose_never_boots_management_only():
    import yaml
    root = Path(__file__).resolve().parents[2]
    for name, service in (("docker-compose.dev.yaml", "backend-dev"), ("docker-compose.prod.yaml", "backend-prod")):
        assert yaml.safe_load((root / name).read_text())["services"][service]["environment"]["SERAPH_MANAGEMENT_ONLY"] == ""
