"""#1204 (A3.3-1, ADR-036 §3/§4/§6): the bundle catalogue, the named ``local``,
``prod`` and ``headless`` profiles, the layered patch validator, the boot-time
refusal and the composition dump's real ``profile`` and ``effective_patch``.
Real files, the real lifespan entry and the real managed launcher; no network."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess

from fastapi import FastAPI
import pytest

from tests.cordis_research import seed_composition_inventory
from tests.support.composition import set_scheduler_default
from tests.test_inference_accounting import accounting_db  # noqa: F401
from src.runtime_plugins import profiles
from src.runtime_plugins.bridge import CordisHost
from src.runtime_plugins.composition_dump import live_composition_dump, main as dump_main, offline_composition_dump
from src.runtime_plugins.ownership import DOMAINS
from src.runtime_plugins.profiles import (BUNDLES, CORE_BUNDLES, OPERATOR_PATCH_FILE, PATCH_ROWS, PATCH_SCHEMA,
                                          PROFILES, CompositionProfileInvalid, Profile, boot_profile,
                                          compose_profile, load_operator_patch, release_profile,
                                          scheduler_enabled)
from src.runtime_plugins.trust import DOMAIN_BUNDLES, TRUST_BUNDLE

REPO = Path(__file__).resolve().parents[2]
SCHEDULER_ROW = "seraph.scheduler.v1#enabled"


@pytest.fixture(autouse=True)
def _no_booted_profile():
    release_profile()
    yield
    release_profile()


def _compose(requested=None, *, environment="development", no_login=False, patch=None, catalogue=None,
             launcher_env_file=None):
    return compose_profile(requested, deployment_environment=environment, local_no_login=no_login,
                           operator_patch=patch, profiles=catalogue, launcher_env_file=launcher_env_file)


def _refused(reason, **kwargs):
    with pytest.raises(CompositionProfileInvalid) as refused:
        _compose(**kwargs)
    assert refused.value.reason == reason, refused.value.reason
    return refused.value


def _write_patch(workspace: Path, rows, *, mode=0o600) -> Path:
    path = workspace / OPERATOR_PATCH_FILE
    path.write_text(json.dumps({"schema": PATCH_SCHEMA, "rows": rows}))
    path.chmod(mode)
    return path


def test_the_bundle_catalogue_is_the_adr_table_and_every_domain_has_one_bundle():
    assert [bundle.name for bundle in BUNDLES] == [
        "seraph-trust", "seraph-agent", "seraph-models", "seraph-capabilities", "seraph-domains",
        "seraph-lifecycle", "seraph-cockpit", "seraph-channels", "seraph-edge", "seraph-headless",
        "seraph-coach"]
    assert [bundle.kind for bundle in BUNDLES][:6] == ["trust", *["core"] * 5]
    assert {domain for bundle in BUNDLES for domain in bundle.domains} == set(DOMAINS) == set(DOMAIN_BUNDLES)
    # Of the app bundles only seraph-cockpit carries domain rows: its interface domains (#1208).
    assert {bundle.name: bundle.domains for bundle in BUNDLES if bundle.kind == "app" and bundle.domains} == {
        "seraph-cockpit": ("seraph.settings.v1", "seraph.http.v1", "seraph.websocket.v1"),
        # #1209: the optional observer and channel interfaces.
        "seraph-channels": ("seraph.channels.v1",), "seraph-edge": ("seraph.observer.v1",)}
    # Every catalogued patch row sits on a non-pinned domain.
    assert all(DOMAIN_BUNDLES[row.runtime_domain] != TRUST_BUNDLE for row in PATCH_ROWS.values())
    assert set(PROFILES) == {"local", "prod", "headless"} and "test" not in PROFILES
    for profile in PROFILES.values():
        assert profile.bundles[0] == TRUST_BUNDLE and set(CORE_BUNDLES) <= set(profile.bundles)
        assert profile.patch == ()
    assert "seraph-cockpit" not in PROFILES["headless"].bundles
    assert "seraph-cockpit" in PROFILES["local"].bundles and "seraph-cockpit" in PROFILES["prod"].bundles


@pytest.mark.parametrize(("environment", "expected"), [
    ("development", "local"), ("test", "local"), ("production", "prod"), (" Prod ", "prod"),
    # Auth and the worker accept any non-production value; so does the derived profile.
    ("", "local"), ("staging", "local"), ("Development ", "local")])
def test_an_existing_install_derives_its_profile_from_the_deployment_environment(environment, expected):
    composed = _compose(None, environment=environment)
    assert (composed.profile.profile_id, composed.source) == (expected, "deployment_environment")
    assert composed.applied == () and composed.effective_patch == []
    assert _compose("", environment=environment).profile.profile_id == expected


def test_headless_is_selectable_in_either_environment():
    for environment in ("development", "production"):
        composed = _compose("headless", environment=environment)
        assert composed.source == "explicit" and composed.profile.env_file is None


def test_profile_selection_refusals():
    _refused("profile_unknown", requested="test")
    _refused("profile_unknown", requested="dsh-base")
    _refused("profile_environment_mismatch", requested="local", environment="production")
    _refused("profile_environment_mismatch", requested="prod", environment="development")
    _refused("profile_environment_mismatch", requested="prod", environment="")
    _refused("profile_environment_mismatch", requested="prod", environment="staging")
    assert _compose("local", environment="staging").profile.profile_id == "local"
    # Startup validation already refuses no-login outside development; a profile never carries it.
    _refused("profile_no_login_forbidden", environment="production", no_login=True)
    _refused("profile_no_login_forbidden", requested="headless", environment="production", no_login=True)


@pytest.mark.parametrize(("bundles", "reason"), [
    ((), "profile_trust_bundle_missing"),
    (("seraph-agent", "seraph-trust"), "profile_trust_bundle_missing"),
    (("seraph-agent",), "profile_trust_bundle_missing"),
    (("seraph-trust", "seraph-agent"), "profile_core_bundle_missing"),
    (("seraph-trust", *CORE_BUNDLES, "dsh-base"), "profile_bundle_unknown"),
    (("seraph-trust", *CORE_BUNDLES, "seraph-trust"), "profile_bundle_duplicate"),
])
def test_a_profile_that_omits_or_reorders_the_pinned_trust_bundle_is_refused(bundles, reason):
    catalogue = {"local": Profile("local", bundles, "non_production", ".env.dev")}
    _refused(reason, requested="local", catalogue=catalogue)


@pytest.mark.parametrize(("row", "reason"), [
    # Pinned services: no layer may touch, replace or reconfigure them (§3).
    ({"id": "seraph.tasks.v1#enabled", "value": False}, "patch_row_pinned"),
    ({"id": "seraph.vault.v1#enabled", "value": False}, "patch_row_pinned"),
    ({"id": "seraph.inference.v1#enabled", "value": True}, "patch_row_pinned"),
    ({"id": "seraph.state.v1#provider", "provider": "dsh-jsonl"}, "patch_row_pinned"),
    ({"id": "seraph.authority.v1#grants", "value": True}, "patch_row_pinned"),
    # Security switches stay startup-validated environment settings (§6).
    ({"id": "operator_auth_local_no_login", "value": True}, "patch_row_security_setting"),
    ({"id": "OPERATOR-AUTH-LOCAL-NO-LOGIN", "value": True}, "patch_row_security_setting"),
    ({"id": "seraph.scheduler.v1#operator_auth_local_no_login", "value": True}, "patch_row_security_setting"),
    ({"id": "seraph.agent-loop.v1#deployment_environment", "value": "development"}, "patch_row_security_setting"),
    # Credentials never travel in a patch: only typed, catalogued values pass.
    ({"id": SCHEDULER_ROW, "value": "ghp_1204_never_a_patch_value"}, "patch_value_invalid"),
    ({"id": SCHEDULER_ROW, "value": 1}, "patch_value_invalid"),
    ({"id": SCHEDULER_ROW, "value": None}, "patch_value_invalid"),
    ({"id": "seraph.connections.v1#token", "value": "secret"}, "patch_row_unknown"),
    ({"id": "seraph.agent-loop.v1#enabled", "value": True}, "patch_row_unknown"),
    ({"id": "seraph.scheduler.v1#provider", "provider": "cron"}, "patch_provider_unreviewed"),
    ({"id": SCHEDULER_ROW, "value": True, "grant": "operator:root"}, "patch_row_invalid"),
    ({"id": SCHEDULER_ROW}, "patch_row_invalid"),
    ({"id": "not a row", "value": True}, "patch_row_invalid"),
    ({"value": True}, "patch_row_invalid"),
    ("seraph.scheduler.v1#enabled=false", "patch_row_invalid"),
])
def test_the_operator_patch_is_a_closed_allow_list(row, reason):
    _refused(reason, patch=[row])


def test_patch_shape_refusals():
    _refused("patch_invalid", patch={"rows": []})
    _refused("patch_row_duplicate", patch=[{"id": SCHEDULER_ROW, "value": True},
                                           {"id": SCHEDULER_ROW, "value": False}])
    _refused("patch_too_large", patch=[{"id": SCHEDULER_ROW, "value": True}] * 65)


def test_a_profile_patch_is_validated_by_the_same_rules():
    pinned = {"local": Profile("local", PROFILES["local"].bundles, "non_production", ".env.dev",
                               ({"id": "seraph.tasks.v1#enabled", "value": False},))}
    _refused("patch_row_pinned", requested="local", catalogue=pinned)


def test_layers_apply_in_order_and_the_operator_layer_wins():
    catalogue = {"local": Profile("local", PROFILES["local"].bundles, "non_production", ".env.dev",
                                  ({"id": SCHEDULER_ROW, "value": False},))}
    profile_only = _compose("local", catalogue=catalogue)
    assert profile_only.effective_patch == [{"id": SCHEDULER_ROW, "value": False, "layer": "profile"}]
    both = _compose("local", catalogue=catalogue, patch=[{"id": SCHEDULER_ROW, "value": True}])
    assert both.applied == ((SCHEDULER_ROW, False, "profile"), (SCHEDULER_ROW, True, "operator"))
    assert both.effective_patch == [{"id": SCHEDULER_ROW, "value": True, "layer": "operator"}]
    assert both.value(SCHEDULER_ROW) == (True, True)
    assert both.digest != profile_only.digest
    assert _compose("local").digest == _compose("local").digest != _compose("headless").digest


def test_the_operator_patch_file_is_read_safely(tmp_path):
    assert load_operator_patch(tmp_path) is None
    _write_patch(tmp_path, [{"id": SCHEDULER_ROW, "value": False}])
    assert load_operator_patch(tmp_path) == [{"id": SCHEDULER_ROW, "value": False}]
    path = tmp_path / OPERATOR_PATCH_FILE
    for mode in (0o620, 0o602):
        path.chmod(mode)
        with pytest.raises(CompositionProfileInvalid) as unsafe:
            load_operator_patch(tmp_path)
        assert unsafe.value.reason == "operator_patch_unsafe"
    path.chmod(0o600)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    path.rename(elsewhere / OPERATOR_PATCH_FILE)
    (tmp_path / OPERATOR_PATCH_FILE).symlink_to(elsewhere / OPERATOR_PATCH_FILE)
    with pytest.raises(CompositionProfileInvalid) as linked:
        load_operator_patch(tmp_path)
    assert linked.value.reason == "operator_patch_unsafe"
    (tmp_path / OPERATOR_PATCH_FILE).unlink()
    os.mkfifo(tmp_path / OPERATOR_PATCH_FILE)
    with pytest.raises(CompositionProfileInvalid) as fifo:
        load_operator_patch(tmp_path)
    assert fifo.value.reason == "operator_patch_unsafe"
    (tmp_path / OPERATOR_PATCH_FILE).unlink()
    for body, reason in ((b"{", "operator_patch_invalid"),
                         (b'{"schema": "seraph-composition-patch.v1", "rows": [], "rows": []}',
                          "operator_patch_invalid"),
                         (b'{"schema": "cordis.patch", "rows": []}', "operator_patch_invalid"),
                         (b'{"schema": "seraph-composition-patch.v1"}', "operator_patch_invalid"),
                         (b" " * (16 * 1024 + 1), "operator_patch_too_large")):
        (tmp_path / OPERATOR_PATCH_FILE).write_bytes(body)
        (tmp_path / OPERATOR_PATCH_FILE).chmod(0o600)
        with pytest.raises(CompositionProfileInvalid) as invalid:
            load_operator_patch(tmp_path)
        assert invalid.value.reason == reason


@pytest.mark.asyncio
async def test_a_patch_row_changes_the_actual_scheduler_activation(tmp_path, monkeypatch,
                                                                    catalogue_scheduler_default):
    from config.settings import settings
    from src.scheduler.engine import init_scheduler, shutdown_scheduler
    from src.scheduler.background_inference import _scheduler_enabled
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "deployment_environment", "development")
    monkeypatch.setattr(settings, "composition_profile", "")
    # No patch: the row's default applies (SCHEDULER_ENABLED is retired, #1337).
    assert boot_profile().effective_patch == [] and scheduler_enabled() is True
    # The retired env value is never read, and a non-default one with no patch row refuses boot.
    monkeypatch.setattr(settings, "scheduler_enabled", False)
    assert scheduler_enabled() is True and scheduler_enabled(False) is True
    with pytest.raises(CompositionProfileInvalid) as refused:
        boot_profile()
    assert (refused.value.reason, refused.value.row_id) == ("env_flag_retired", SCHEDULER_ROW)
    _write_patch(tmp_path, [{"id": SCHEDULER_ROW, "value": True}])
    assert boot_profile().value(SCHEDULER_ROW) == (True, True)
    # The patch row decides, in every reader.
    assert scheduler_enabled() is True and scheduler_enabled(False) is True
    monkeypatch.setattr(settings, "scheduler_enabled", True)
    _write_patch(tmp_path, [{"id": SCHEDULER_ROW, "value": False}])
    composed = boot_profile()
    assert composed.effective_patch == [{"id": SCHEDULER_ROW, "value": False, "layer": "operator"}]
    assert scheduler_enabled() is False and scheduler_enabled(True) is False and _scheduler_enabled() is False
    try:
        assert init_scheduler() is None
    finally:
        shutdown_scheduler()
    release_profile()
    assert scheduler_enabled() is True


@pytest.mark.asyncio
async def test_the_lifespan_refuses_an_invalid_composition_before_any_provider_starts(tmp_path, monkeypatch):
    from config.settings import settings
    from src.runtime_plugins.application import compose_application as lifespan
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "deployment_environment", "development")
    monkeypatch.setattr(settings, "composition_profile", "")
    _write_patch(tmp_path, [{"id": "seraph.tasks.v1#enabled", "value": False}])
    app = FastAPI()
    with pytest.raises(CompositionProfileInvalid) as refused:
        async with lifespan(app):
            pytest.fail("a refused composition must not boot")
    assert refused.value.reason == "patch_row_pinned"
    # No provider worker was created, so no lock was taken and no database opened.
    assert not hasattr(app.state, "provider_worker")
    assert not (tmp_path / "seraph.db").exists()
    assert profiles.booted_profile() is None
    monkeypatch.setattr(settings, "composition_profile", "prod")
    (tmp_path / OPERATOR_PATCH_FILE).unlink()
    with pytest.raises(CompositionProfileInvalid) as mismatch:
        async with lifespan(app):
            pytest.fail("prod must not boot in development")
    assert mismatch.value.reason == "profile_environment_mismatch"
    assert "COMPOSITION_PROFILE" in profiles.recovery_text(mismatch.value)
    assert OPERATOR_PATCH_FILE in profiles.recovery_text(refused.value)


def _bundle_status(dump):
    return {bundle["bundle"]: bundle["status"] for bundle in dump["bundles"]}


@pytest.mark.asyncio
async def test_the_dump_shows_the_booted_profile_and_effective_patch(accounting_db, monkeypatch):  # noqa: F811
    from config.settings import settings
    await seed_composition_inventory()
    workspace = Path(settings.workspace_dir)
    monkeypatch.setattr(settings, "composition_profile", "headless")
    monkeypatch.setattr(settings, "deployment_environment", "development")
    _write_patch(workspace, [{"id": SCHEDULER_ROW, "value": False}])
    composed = boot_profile()
    live = await live_composition_dump(CordisHost())
    offline = offline_composition_dump(workspace, profile="headless")
    for dump in (live, offline):
        assert dump["profile"] == {"state": "valid", "reason": None, "profile_id": "headless", "source": "explicit",
                                   "env_file": None, "bundles": list(PROFILES["headless"].bundles),
                                   "operator_patch": "present", "digest": composed.digest}
        assert dump["effective_patch"] == [{"id": SCHEDULER_ROW, "value": False, "layer": "operator"}]
        status = _bundle_status(dump)
        assert status["seraph-cockpit"] == "not_selected" and status["seraph-edge"] == "not_selected"
        assert status["seraph-trust"] == status["seraph-headless"] == "selected"
        assert {bundle["bundle"]: bundle["kind"] for bundle in dump["bundles"]}["seraph-cockpit"] == "app"
    # Before any boot, the live dump says so rather than guessing.
    release_profile()
    assert (await live_composition_dump(CordisHost()))["profile"] is None
    bundle_status = _bundle_status(await live_composition_dump(CordisHost()))
    assert bundle_status.pop("seraph-coach") == "not_selected"
    assert set(bundle_status.values()) == {"declared"}


@pytest.mark.asyncio
async def test_an_invalid_patch_shows_in_the_offline_dump_without_echoing_its_text(
        accounting_db, capsys):  # noqa: F811
    from config.settings import settings
    await seed_composition_inventory()
    workspace = Path(settings.workspace_dir)
    secret = "ghp_1204_operator_typed_this_into_a_row"
    _write_patch(workspace, [{"id": f"seraph.connections.v1#{secret[:20].lower()}", "value": secret}])
    assert dump_main(["dump", "--workspace", str(workspace)]) == 1
    printed = capsys.readouterr().out
    dump = json.loads(printed)
    assert dump["profile"] == {"state": "invalid", "reason": "patch_row_unknown", "row_id": "redacted"}
    assert dump["effective_patch"] == [] and secret not in printed and secret[:20].lower() not in printed
    _write_patch(workspace, [{"id": SCHEDULER_ROW, "value": True}])
    assert dump_main(["dump", "--workspace", str(workspace)]) == 0
    capsys.readouterr()
    assert dump_main(["dump", "--workspace", str(workspace), "--profile", "prod"]) == 1
    assert json.loads(capsys.readouterr().out)["profile"]["reason"] == "profile_environment_mismatch"


@pytest.mark.asyncio
async def test_manage_sh_composition_dump_passes_the_profile_selection(accounting_db, tmp_path):  # noqa: F811
    from config.settings import settings
    await seed_composition_inventory()
    workspace = Path(settings.workspace_dir)
    launcher = tmp_path / "launcher"
    launcher.mkdir()
    shutil.copy2(REPO / "manage.sh", launcher / "manage.sh")
    (launcher / "backend").symlink_to(REPO / "backend")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    for selection, expected in (("", "local"), ("headless", "headless")):
        (launcher / ".env.dev").write_text(f"LOCAL_WORKSPACE_DIR={workspace}\nCOMPOSITION_PROFILE={selection}\n"
                                           "DEPLOYMENT_ENVIRONMENT=development\n")
        result = subprocess.run(["bash", str(launcher / "manage.sh"), "-e", "dev", "composition", "dump"],
                                cwd=launcher, env=env, capture_output=True, text=True, timeout=120, check=False)
        assert result.returncode == 0, result.stdout + result.stderr
        assert json.loads(result.stdout)["profile"]["profile_id"] == expected
    (launcher / ".env.dev").write_text(f"LOCAL_WORKSPACE_DIR={workspace}\nCOMPOSITION_PROFILE=prod\n")
    refused = subprocess.run(["bash", str(launcher / "manage.sh"), "-e", "dev", "composition", "dump"],
                             cwd=launcher, env=env, capture_output=True, text=True, timeout=120, check=False)
    assert refused.returncode == 1
    assert json.loads(refused.stdout)["profile"]["reason"] == "profile_environment_mismatch"


def test_the_operator_patch_file_is_not_agent_writable(tmp_path, monkeypatch):
    from config.settings import settings
    from src.workspace.state_registry import AgentWorkspaceAccess, canonical_agent_workspace_access
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    _write_patch(tmp_path, [{"id": SCHEDULER_ROW, "value": False}])
    assert canonical_agent_workspace_access(tmp_path, tmp_path / OPERATOR_PATCH_FILE) is AgentWorkspaceAccess.DENIED


def test_recovery_text_never_echoes_uncatalogued_operator_text():
    secret = "ghp_1204_in_a_row_id\nforged log line"
    refused = _refused("patch_row_invalid", patch=[{"id": secret, "value": True}])
    text = profiles.recovery_text(refused)
    assert "ghp_1204" not in text and "forged" not in text and "redacted" in text
    pinned = _refused("patch_row_pinned", patch=[{"id": "seraph.tasks.v1#enabled", "value": False}])
    assert "redacted" in profiles.recovery_text(pinned)


def test_the_patch_file_owner_must_be_the_service_user_root_or_the_workspace_owner(tmp_path, monkeypatch):
    _write_patch(tmp_path, [{"id": SCHEDULER_ROW, "value": False}])
    real_stat = os.stat
    own = os.getuid()
    # The file is owned by us; pretend the service user is someone else.
    monkeypatch.setattr(profiles.os, "getuid", lambda: own + 4242)
    # Workspace directory owned by a third uid: our file now has a foreign owner.
    monkeypatch.setattr(profiles.os, "stat", lambda path, *a, **k: type("S", (), {"st_uid": own + 99})()
                        if Path(path) == tmp_path else real_stat(path, *a, **k))
    if own != 0:
        with pytest.raises(CompositionProfileInvalid) as foreign:
            load_operator_patch(tmp_path)
        assert foreign.value.reason == "operator_patch_unsafe"
    # A host-written file in a bind mount: owned by the workspace directory's owner.
    monkeypatch.setattr(profiles.os, "stat", lambda path, *a, **k: type("S", (), {"st_uid": own})()
                        if Path(path) == tmp_path else real_stat(path, *a, **k))
    assert load_operator_patch(tmp_path) == [{"id": SCHEDULER_ROW, "value": False}]


@pytest.mark.asyncio
async def test_the_lifecycle_and_programme_digest_gates_see_the_booted_patch(db, tmp_path, monkeypatch):
    # A disabled scheduler is recorded in the durable background_job_status table (#1025 D2).
    from config.settings import settings
    from src.guardian.programme_digest import source_schedule
    from src.runtime_plugins.lifecycle import RuntimeLifecycle
    from src.runtime_plugins.ownership import SCHEDULER_DOMAIN
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "deployment_environment", "development")
    monkeypatch.setattr(settings, "composition_profile", "")
    _write_patch(tmp_path, [{"id": SCHEDULER_ROW, "value": False}])
    boot_profile()
    programme = {"state": "active", "reason_code": None, "cadence": "daily"}
    blocked = source_schedule(programme, [], None)
    assert (blocked.next_source_state, blocked.next_source_reason) == ("unavailable", "scheduler_disabled")
    lifecycle = RuntimeLifecycle()
    lifecycle.managed = True
    lifecycle.scheduler_enabled = scheduler_enabled()
    status = await lifecycle.activate(SCHEDULER_DOMAIN)
    assert (status["state"], status["reason"]) == ("disabled", "scheduler_disabled")
    assert SCHEDULER_ROW in status["recovery"]
    # The lifespan hands runtime_lifecycle.start this same effective value.
    import inspect
    from src.runtime_plugins import application as app_module
    assert "scheduler_enabled=profile_scheduler_enabled())" in inspect.getsource(app_module)


def test_a_profile_refuses_a_launcher_that_read_another_env_file(tmp_path, monkeypatch):
    """#1417: ``Profile.env_file`` is checked against the env file the launcher names."""
    assert _compose(launcher_env_file=".env.dev").profile.profile_id == "local"
    assert _compose("prod", environment="production", launcher_env_file=".env.prod").profile.profile_id == "prod"
    # No managed launcher (tests, offline tools): nothing to compare.
    assert _compose(launcher_env_file=None).profile.profile_id == "local"
    # headless names no env file, so either launcher may start it.
    for env_file in (".env.dev", ".env.prod"):
        assert _compose("headless", launcher_env_file=env_file).profile.profile_id == "headless"
    refused = _refused("profile_env_file_mismatch", launcher_env_file=".env.prod")
    assert "profile_env_file_mismatch" in profiles.recovery_text(refused)
    _refused("profile_env_file_mismatch", requested="prod", environment="production", launcher_env_file=".env.dev")
    # boot_profile reads the launcher's marker from its own environment.
    from config.settings import settings
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "deployment_environment", "development")
    monkeypatch.setattr(settings, "composition_profile", "")
    monkeypatch.setenv(profiles.LAUNCHER_ENV_FILE_ENV, ".env.prod")
    with pytest.raises(CompositionProfileInvalid) as booted:
        boot_profile()
    assert booted.value.reason == "profile_env_file_mismatch" and profiles.booted_profile() is None
    monkeypatch.setenv(profiles.LAUNCHER_ENV_FILE_ENV, ".env.dev")
    assert boot_profile().profile.profile_id == "local"


def test_every_managed_launcher_names_the_env_file_it_read():
    manage = (REPO / "manage.sh").read_text()
    assert '"SERAPH_LAUNCHER_ENV_FILE=$(basename "$ENV_FILE")"' in manage  # local run
    assert '"SERAPH_LAUNCHER_ENV_FILE=.env.prod"' in manage  # native production host
    for compose, env_file in (("docker-compose.dev.yaml", ".env.dev"), ("docker-compose.prod.yaml", ".env.prod")):
        text = (REPO / compose).read_text()
        assert f"      - {env_file}\n" in text and f"SERAPH_LAUNCHER_ENV_FILE: {env_file}\n" in text, compose


def test_an_unbooted_process_ignores_the_operator_patch_and_a_boot_applies_it(tmp_path, monkeypatch):
    """#1417: the ``_booted is None`` fallback of ``effective_row`` reads only the base, here the row default (#1337)."""
    from config.settings import settings
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "deployment_environment", "development")
    monkeypatch.setattr(settings, "composition_profile", "")
    set_scheduler_default(monkeypatch, True)
    _write_patch(tmp_path, [{"id": SCHEDULER_ROW, "value": False}])
    assert profiles.booted_profile() is None
    # Not booted: the patch on disk is not consulted, by either reader.
    assert profiles.effective_row(SCHEDULER_ROW) is True and scheduler_enabled(True) is True
    boot_profile()
    assert profiles.effective_row(SCHEDULER_ROW) is False and scheduler_enabled(True) is False
