"""Offline CPU-host launch and private-listener contract tests."""

from __future__ import annotations

from pathlib import Path
import json
import os
import shlex
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

from production_preflight import build_preflight_report, main  # noqa: E402
from src.workspace import ProductionWorkspace  # noqa: E402


def _production_env(workspace: Path) -> dict[str, str]:
    return {
        "DEPLOYMENT_ENVIRONMENT": "production",
        "OPERATOR_AUTH_SECRET": "operator-secret-for-test",
        "OPERATOR_AUTH_SECRET_HASH": "",
        "WORKSPACE_DIR": str(workspace),
        "OPENROUTER_PROVIDER_ONLY": "true",
        "OPENROUTER_ALLOW_FALLBACKS": "false",
        "FALLBACK_MODEL": "",
        "FALLBACK_MODELS": "",
        "FALLBACK_LLM_API_BASE": "",
    }


def test_missing_gpu_and_vlm_do_not_block_cpu_core(tmp_path):
    report = build_preflight_report(_production_env(tmp_path))

    assert report["host_profile"] == "cpu"
    assert report["host_mode"] == "container"
    assert report["core"]["status"] == "ready"
    # #1398: the receipt is NEAR TEE (ADR-035), set up in Settings, never live here.
    assert report["inference"]["provider"] == "near_tee"
    assert report["inference"]["route"] == "https://cloud-api.near.ai/v1"
    assert report["inference"]["status"] == "configuration_required"
    assert report["inference"]["configuration_status"] == "settings_owned"
    assert report["inference"]["reasons"] == []
    assert report["inference"]["live_proof"] == "unknown"
    assert report["inference"]["probe_performed"] is False
    assert all(value == "not_required" for value in report["dependencies"].values())
    mount_check = next(
        check for check in report["core"]["checks"] if check["name"] == "canonical_workspace_mount"
    )
    assert mount_check["status"] == "deferred"


def test_production_core_requires_exactly_one_server_side_auth_credential(tmp_path):
    missing = _production_env(tmp_path)
    missing["OPERATOR_AUTH_SECRET"] = ""
    report = build_preflight_report(missing)
    assert report["core"]["status"] == "configuration_required"
    assert any(check["name"] == "operator_auth" for check in report["core"]["checks"])

    both = _production_env(tmp_path)
    both["OPERATOR_AUTH_SECRET_HASH"] = "pbkdf2_sha256$600000$c2FsdA==$ZGlnZXN0"
    report = build_preflight_report(both)
    assert report["core"]["status"] == "invalid"

    malformed = _production_env(tmp_path)
    malformed["OPERATOR_AUTH_SECRET"] = ""
    malformed["OPERATOR_AUTH_SECRET_HASH"] = "x"
    report = build_preflight_report(malformed)
    assert report["core"]["status"] == "invalid"
    auth_check = next(check for check in report["core"]["checks"] if check["name"] == "operator_auth")
    assert auth_check["detail"] == (
        "operator PBKDF2 hash has invalid shape; in .env.prod put it in single quotes, because it contains $")


def test_stock_hash_only_production_env_resolves_the_channel_signing_key(tmp_path):
    def channel_check(env):
        report = build_preflight_report(env)
        return report, next(check for check in report["core"]["checks"] if check["name"] == "channel_signing_key")
    stock = _production_env(tmp_path)
    stock["OPERATOR_AUTH_SECRET"] = ""
    stock["OPERATOR_AUTH_SECRET_HASH"] = "pbkdf2_sha256$600000$" + "A" * 22 + "==$" + "B" * 43 + "="
    report, check = channel_check(stock)
    assert report["core"]["status"] == "ready", report["core"]
    assert check == {"name": "channel_signing_key", "status": "ready",
                     "detail": "derived from the workspace vault key, generated on first use"}
    (tmp_path / ".vault-key").write_text("vault\n", encoding="utf-8")
    (tmp_path / ".vault-key").chmod(0o644)
    assert channel_check(stock)[1]["status"] == "invalid"  # startup refuses it too (#1203)
    (tmp_path / ".vault-key").chmod(0o600)
    assert channel_check(stock)[1]["detail"] == "derived from the workspace vault key"
    (tmp_path / ".vault-key").unlink()
    (tmp_path / ".vault-key").mkdir()
    report, check = channel_check(stock)
    assert check["status"] == "invalid" and report["core"]["status"] == "invalid"
    stock["CAPABILITY_JOURNAL_SECRET"] = "dedicated-server-secret"
    assert channel_check(stock)[1]["detail"] == "explicit server secret signs channel origins and links"


def test_near_receipt_stays_unverified_and_names_every_extra_route(tmp_path):
    env = _production_env(tmp_path)
    report = build_preflight_report(env)
    assert report["inference"]["status"] == "configuration_required"
    assert report["inference"]["local_fallback"] == "disabled"

    env.update(FALLBACK_MODEL="other/model", LOCAL_LLM_API_BASE="http://127.0.0.1:11434",
               OPENROUTER_PROVIDER_ONLY="false", OPENROUTER_ALLOW_FALLBACKS="true")
    report = build_preflight_report(env)
    assert report["core"]["status"] == "ready"
    assert report["inference"]["configuration_status"] == "configuration_required"
    # ADR-040: a retired local-model variable is ignored, listed by name only.
    assert report["inference"]["reasons"] == ["fallback_route_configured",
                                              "openrouter_only_mode_disabled", "openrouter_fallbacks_enabled"]
    assert report["inference"]["ignored_retired_env"] == ["LOCAL_LLM_API_BASE"]
    assert report["inference"]["probe_performed"] is False


def test_retired_local_model_env_is_listed_by_name_and_never_fails(tmp_path):
    import production_preflight
    from config.settings import RETIRED_LOCAL_MODEL_ENV_NAMES

    assert production_preflight.RETIRED_LOCAL_MODEL_ENV_NAMES == RETIRED_LOCAL_MODEL_ENV_NAMES
    env = _production_env(tmp_path)
    clean = build_preflight_report(env)
    assert clean["inference"]["ignored_retired_env"] == []
    env.update({name: "secret-value-never-shown" for name in RETIRED_LOCAL_MODEL_ENV_NAMES})
    report = build_preflight_report(env)
    assert report["inference"]["reasons"] == clean["inference"]["reasons"]
    assert report["inference"]["configuration_status"] == clean["inference"]["configuration_status"]
    assert report["inference"]["ignored_retired_env"] == list(RETIRED_LOCAL_MODEL_ENV_NAMES)
    assert report["core"]["status"] == clean["core"]["status"]
    assert "secret-value-never-shown" not in json.dumps(report)
    lower = build_preflight_report({**_production_env(tmp_path), "seraph_vlm_mode": "gpu-server"})
    assert lower["inference"]["ignored_retired_env"] == ["SERAPH_VLM_MODE"]


@pytest.mark.parametrize(("change", "reason"), [
    ({"OPENROUTER_DATA_COLLECTION": "allow"}, "openrouter_data_policy_not_deny"),
    ({"OPENROUTER_REQUIRE_PARAMETERS": "false"}, "openrouter_parameter_requirement_disabled"),
    ({"LLM_API_BASE": "https://example.test/v1"}, "openrouter_api_base_not_canonical"),
    ({"LLM_API_BASE": "http://openrouter.ai/api/v1"}, "openrouter_route_not_https"),
])
def test_loosened_retired_route_pins_stay_reported(tmp_path, change, reason):
    """#1398 keeps the receipt exactly as strict for every pin that weakens the route."""
    env = _production_env(tmp_path)
    env.update(change)
    report = build_preflight_report(env)
    assert reason in report["inference"]["reasons"]
    assert report["inference"]["configuration_status"] == "configuration_required"
    # The canonical base, set explicitly as Compose does, is not a reason.
    env = _production_env(tmp_path)
    env["LLM_API_BASE"] = "https://openrouter.ai/api/v1"
    assert build_preflight_report(env)["inference"]["reasons"] == []


def test_no_default_model_is_invented_for_the_settings_owned_slots(tmp_path):
    report = build_preflight_report(_production_env(tmp_path))
    assert "model" not in report["inference"]
    assert report["inference"]["slots"] == "settings_owned"
    assert report["inference"]["credential"] == "settings_owned"


def test_preflight_cli_only_blocks_unstartable_core(tmp_path, monkeypatch, capsys):
    env = _production_env(tmp_path)
    monkeypatch.setattr("production_preflight.os.environ", env)

    assert main(["--format", "json"]) == 0
    output = capsys.readouterr().out
    assert '"status": "configuration_required"' in output
    assert '"host_profile": "cpu"' in output

    env["OPERATOR_AUTH_SECRET"] = ""
    assert main(["--format", "json"]) == 78

    env_file = tmp_path / ".env.prod"
    env_file.write_text(
        "\n".join(
            (
                "DEPLOYMENT_ENVIRONMENT=production",
                "OPERATOR_AUTH_SECRET=from-file",
                f"WORKSPACE_DIR={tmp_path}",
            )
        )
        + "\n"
    )
    monkeypatch.setattr("production_preflight.os.environ", {})
    assert main(["--env-file", str(env_file), "--format", "json"]) == 0
    assert '"host_profile": "cpu"' in capsys.readouterr().out


def test_production_compose_keeps_backend_private_and_has_no_gpu_or_vlm_gate():
    compose = (ROOT / "docker-compose.prod.yaml").read_text()
    backend = compose.split("\n  backend-prod:\n", 1)[1].split("\nnetworks:\n", 1)[0]

    assert "ports:" not in backend
    assert '      - "8003"' in backend
    assert "production_preflight.py --format json" in backend
    assert "http://127.0.0.1:8003/health" in backend
    assert "nvidia" not in compose.lower()
    assert "cuda" not in compose.lower()
    assert "gpu-model" not in compose
    assert "vlm-wrapper" not in compose
    assert "8000" not in compose
    assert "8001" not in compose
    # ADR-040: retired local-model names are ignored, so nothing pins them.
    assert "LOCAL_LLM_API_BASE" not in compose
    assert "SERAPH_VLM" not in compose
    assert 'SERAPH_PRODUCTION_MOUNT_CHECK: "true"' in compose
    assert "SERAPH_PRODUCTION_MOUNT_SOURCE" in compose


def test_production_mount_preflight_fails_closed_without_mountinfo(tmp_path):
    env = _production_env(tmp_path)
    env["WORKSPACE_DIR"] = "/app/data"
    env["SERAPH_PRODUCTION_MOUNT_CHECK"] = "true"
    env["BACKEND_DATA_PATH_PROD"] = str(tmp_path)
    env["SERAPH_PRODUCTION_MOUNT_SOURCE"] = "/dev/test"
    env["SERAPH_PRODUCTION_BIND_IDENTITY"] = ProductionWorkspace(host_root=tmp_path).bind_identity_digest
    report = build_preflight_report(env)
    mount_check = next(
        check for check in report["core"]["checks"] if check["name"] == "canonical_workspace_mount"
    )
    assert mount_check["status"] == "invalid"


def test_frontend_dev_server_binds_loopback_unless_docker_dev_opts_in():
    import re

    vite_config = (ROOT / "frontend" / "vite.config.ts").read_text()
    compose = (ROOT / "docker-compose.dev.yaml").read_text()

    # server.host is either a loopback literal or a variable whose fallback is
    # loopback and whose override is a non-VITE_ (server-only) env name.
    host = re.search(r"\bserver\s*:\s*\{[^}]*?\bhost\s*:\s*([^,\n]+)", vite_config, re.S)
    assert host is not None
    expression = host.group(1).strip()
    if not re.fullmatch(r"[\"'](?:127\.0\.0\.1|localhost)[\"']", expression):
        binding = re.search(rf"\b{re.escape(expression)}\s*=\s*([^;\n]+)", vite_config)
        assert binding is not None, expression
        env_names = re.findall(r"process\.env\.([A-Z0-9_]+)", binding.group(1))
        assert env_names and not any(name.startswith("VITE_") for name in env_names)
        assert re.search(r"(?:\|\||\?\?)\s*[\"'](?:127\.0\.0\.1|localhost)[\"']\s*$", binding.group(1).strip())
    assert not re.search(r"\bhost\s*:\s*[\"']0\.0\.0\.0[\"']", vite_config)

    frontend = compose[compose.index("frontend-dev:"):]
    assert re.search(r"\bSERAPH_DEV_SERVER_HOST\s*:\s*[\"']?0\.0\.0\.0", frontend)
    published = re.findall(r"^\s*-\s*[\"']?([0-9.:]+)[\"']?\s*(?:#.*)?$", compose, re.M)
    port_mappings = [item for item in published if item.count(":") >= 1]
    assert port_mappings and all(item.startswith("127.0.0.1:") for item in port_mappings)


def test_managed_local_ports_bind_loopback_and_production_env_uses_prod_paths():
    manage = (ROOT / "manage.sh").read_text()
    env = (ROOT / "env.prod.example").read_text()

    # The management-only server, native managed_serving, and legacy managed_entry.
    assert manage.count('--host 127.0.0.1 --port "$LOCAL_BACKEND_PORT"') == 3
    assert '--host 127.0.0.1 --port "$4"' in manage
    assert '--host 0.0.0.0' not in manage
    assert "reject_prod_local_stack" in manage
    assert "production authentication requires HTTPS" in manage
    assert 'exit "$LOCAL_EXIT_STATUS"' in manage
    assert "HOST_DATA_ROOT_PROD=/srv/seraph/docker-data/prod" in env
    assert "BACKEND_DATA_PATH_PROD=/srv/seraph/docker-data/prod/backend/data" in env
    assert "BACKEND_LOGS_PATH_PROD=/srv/seraph/docker-data/prod/backend/logs" in env
    assert "SERAPH_PRODUCTION_MOUNT_CHECK=false" in env
    assert "SERAPH_PRODUCTION_BIND_IDENTITY=" in env
    assert "LOCAL_LLM_API_BASE=" not in env
    assert "SERAPH_VLM_BASE_URL=" not in env
    assert "SERAPH_VLM_BACKEND_URL=" not in env
    assert "OPERATOR_AUTH_COOKIE_SECURE=true" in env
    assert "OPERATOR_AUTH_ALLOWED_ORIGINS=https://localhost" in env
    assert "refresh_production_bind_identity" in manage
    assert 'COMMAND" = "up"' in manage
    assert 'export SERAPH_PRODUCTION_BIND_IDENTITY="$identity"' in manage


def test_prod_local_up_rejects_plain_http_before_start(tmp_path):
    started = tmp_path / "started"
    script = "\n".join(
        (
            "set -u",
            "export SERAPH_MANAGE_SOURCE_ONLY=true",
            f"source {shlex.quote(str(ROOT / 'manage.sh'))}",
            "PROG_NAME=./manage.sh",
            "ENV=prod",
            f"LOCAL_WORKSPACE_DIR={shlex.quote(str(tmp_path / 'resolved-workspace'))}",
            f"PID_DIR={shlex.quote(str(tmp_path / 'pids'))}",
            f"LOG_DIR={shlex.quote(str(tmp_path / 'logs'))}",
            f"start_local_backend() {{ printf started > {shlex.quote(str(started))}; return 0; }}",
            "local_up",
        )
    )
    result = subprocess.run(["bash", "-c", script], text=True, capture_output=True, check=False)

    assert result.returncode == 1
    assert "production authentication requires HTTPS" in result.stderr
    assert "Use './manage.sh -e prod host up' (native host, recommended" in result.stderr
    assert "or './manage.sh -e prod up -d' (Docker" in result.stderr
    assert not started.exists()


def test_local_tmp_defaults_resolve_symlinked_temp_base(tmp_path):
    real_tmp = tmp_path / "private" / "tmp dir"
    real_tmp.mkdir(parents=True)
    linked_tmp = tmp_path / "tmp"
    linked_tmp.symlink_to(real_tmp, target_is_directory=True)
    script = "\n".join(
        (
            "set -u",
            "export SERAPH_MANAGE_SOURCE_ONLY=true",
            f"source {shlex.quote(str(ROOT / 'manage.sh'))}",
            f"default_tmp_root {shlex.quote(str(linked_tmp))}",
            f"default_tmp_root {shlex.quote(str(tmp_path / 'missing'))}",
        )
    )
    result = subprocess.run(["bash", "-c", script], text=True, capture_output=True, check=False)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [os.path.realpath(real_tmp), str(tmp_path / "missing")]

    manage = (ROOT / "manage.sh").read_text()
    assert 'SERAPH_DEFAULT_TMP_ROOT="$(default_tmp_root /tmp)"' in manage
    assert 'LOCAL_WORKSPACE_DIR="${LOCAL_WORKSPACE_DIR:-$SERAPH_DEFAULT_TMP_ROOT/seraph-dev-data}"' in manage
    assert 'LOCAL_LLM_LOG_DIR="${LOCAL_LLM_LOG_DIR:-$SERAPH_DEFAULT_TMP_ROOT/seraph-dev-logs}"' in manage
    assert ":-/tmp/seraph-dev" not in manage


def test_preflight_script_is_dependency_free_and_does_not_open_provider_sockets():
    source = (BACKEND / "production_preflight.py").read_text()
    assert "urllib.request" not in source
    assert "urlopen" not in source
    assert "import socket" not in source
    compile(source, str(BACKEND / "production_preflight.py"), "exec")

    env = os.environ.copy()
    env.update(_production_env(BACKEND / "test-workspace"))
    result = subprocess.run(
        [sys.executable, str(BACKEND / "production_preflight.py"), "--format", "json"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0
    assert '"probe_performed": false' in result.stdout


def test_keyless_cordis_cli_uses_the_backend_interpreter_not_a_bare_python3():
    """#1168: under env -i a version-manager python3 shim fails without $HOME."""
    import re

    manage = (ROOT / "manage.sh").read_text()
    assert "function cordis_cli_python()" in manage
    assert '"$SCRIPT_DIR/backend/.venv/bin/python"' in manage
    assert not re.search(r"^\s*python3 (-B )?-m src\.runtime_plugins\.cli", manage, re.M)
    # The two keyless Cordis CLI paths, the #1198 composition dump and the
    # #1277 local workspace lifecycle CLI.
    assert manage.count('"$(cordis_cli_python)"') == 4
    assert not re.search(r"^\s*python3 (-B )?-m src\.runtime_plugins\.composition_dump", manage, re.M)
