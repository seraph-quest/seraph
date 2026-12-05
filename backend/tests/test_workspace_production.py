from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from src.workspace import (
    DuplicateWorkspaceOwnerError,
    ProductionWorkspace,
    ProductionWorkspaceConfigurationError,
    ProductionWorkspaceError,
    ProductionWorkspaceMountError,
    WorkspaceLifecycleError,
    backup_workspace,
    canonical_workspace_registry,
    maintenance_fence,
    reconcile_production_rollback,
    read_lifecycle_receipt,
    runtime_workspace_owner,
    resolve_production_workspace,
    validate_container_workspace_mount,
)


ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "backend" / "workspace_cli.py"


def test_accounting_maintenance_imports_without_runtime_dependencies():
    completed = subprocess.run([sys.executable, "-S", "-c", "import src.workspace.accounting_continuity"],
        env={**os.environ, "PYTHONPATH": str(ROOT / "backend")}, cwd=ROOT,
        capture_output=True, text=True, timeout=10)
    assert completed.returncode == 0, completed.stderr


def test_lifecycle_directory_migration_crash_and_idempotency(tmp_path, monkeypatch):
    from src.workspace import production
    root = tmp_path / "managed-data"
    root.mkdir()
    workspace = ProductionWorkspace(host_root=root)
    legacy = root.parent / f".{root.name}.workspace-lifecycle.json"
    receipt = {"status": "ready", "operation": "backup", "secret_values_included": False}
    legacy.write_text(json.dumps(receipt))
    original_write = production.write_lifecycle_receipt
    def crash_after_atomic_write(*args, **kwargs):
        original_write(*args, **kwargs)
        raise RuntimeError("injected migration crash")
    monkeypatch.setattr(production, "write_lifecycle_receipt", crash_after_atomic_write)
    with pytest.raises(RuntimeError, match="migration crash"):
        production.prepare_lifecycle_directory(workspace)
    assert legacy.exists()
    assert read_lifecycle_receipt(workspace) == receipt
    monkeypatch.setattr(production, "write_lifecycle_receipt", original_write)
    assert production.prepare_lifecycle_directory(workspace) == workspace.lifecycle_directory
    assert not legacy.exists()
    assert production.prepare_lifecycle_directory(workspace) == workspace.lifecycle_directory
    assert all(read_lifecycle_receipt(workspace)[key] == value for key, value in receipt.items())
    assert read_lifecycle_receipt(workspace)["deployment_binding"]["root_path_digest"] == workspace.identity_digest


def test_lifecycle_witness_regression_and_legacy_mismatch_fail_closed(tmp_path):
    from src.workspace.production import prepare_lifecycle_directory, write_lifecycle_receipt
    root = tmp_path / "managed-data"
    root.mkdir()
    workspace = ProductionWorkspace(host_root=root)
    witness = {"deployment_id": "deployment-fixed", "revision": 4, "ledger_digest": "a" * 64}
    latest = {"secret_values_included": False, "inference_accounting": witness}
    write_lifecycle_receipt(workspace, latest)
    with pytest.raises(ProductionWorkspaceError, match="cannot regress"):
        write_lifecycle_receipt(workspace, {"secret_values_included": False, "inference_accounting": {**witness, "revision": 3}})
    assert read_lifecycle_receipt(workspace) == latest
    legacy = root.parent / f".{root.name}.workspace-lifecycle.json"
    legacy.write_text(json.dumps({"secret_values_included": False, "status": "old"}))
    with pytest.raises(ProductionWorkspaceError, match="requires reconciliation"):
        prepare_lifecycle_directory(workspace)
    assert legacy.exists() and read_lifecycle_receipt(workspace) == latest


def test_managed_descriptor_directory_migration_is_exact_after_crash(tmp_path, monkeypatch):
    from src.workspace import production
    root = tmp_path / "prior-root"
    root.mkdir()
    legacy = ProductionWorkspace(host_root=root, lifecycle_path=root.parent / f"{root.name}.lifecycle")
    prior = {"status": "ready", "operation": "backup", "secret_values_included": False}
    production.write_lifecycle_receipt(legacy, prior)
    monkeypatch.setenv("SERAPH_WORKSPACE_LIFECYCLE_PATH", str(tmp_path / "managed-profile" / "workspace-lifecycle"))
    managed = ProductionWorkspace(host_root=root)
    write = production.write_lifecycle_receipt
    def injected_gap(*args, **kwargs):
        write(*args, **kwargs)
        raise RuntimeError("injected descriptor relocation gap")
    monkeypatch.setattr(production, "write_lifecycle_receipt", injected_gap)
    with pytest.raises(RuntimeError, match="relocation gap"):
        production.prepare_lifecycle_directory(managed)
    assert read_lifecycle_receipt(legacy) == prior and read_lifecycle_receipt(managed) == prior
    monkeypatch.setattr(production, "write_lifecycle_receipt", write)
    production.prepare_lifecycle_directory(managed)
    ready = read_lifecycle_receipt(managed)
    assert ready["deployment_binding"]["root_path_digest"] == managed.identity_digest
    assert ready["legacy_lifecycle_migration"]["source_receipt_digest"]
    production.prepare_lifecycle_directory(managed)
    assert read_lifecycle_receipt(managed) == ready
    production.write_lifecycle_receipt(legacy, {**prior, "operation": "newer-unretained"})
    with pytest.raises(ProductionWorkspaceError, match="generations differ"):
        production.prepare_lifecycle_directory(managed)


def _workspace(tmp_path: Path) -> Path:
    root = tmp_path / "production-data"
    (root / "artifacts").mkdir(parents=True)
    for directory in (
        "extensions",
        "skills",
        "workflows",
        "runbooks",
        "plans",
        "reports",
        "notes",
    ):
        (root / directory).mkdir()
    for filename in (
        "mcp-servers.json",
        "stdio-proxies.json",
        "extensions-state.json",
        "starter-packs.json",
        "model-fabric-settings.json",
        "screen-analysis-settings.json",
    ):
        (root / filename).write_text("{}\n", encoding="utf-8")
    (root / ".vault-key").write_text("SECRET-SENTINEL\n", encoding="utf-8")
    (root / "soul.md").write_text("canonical\n", encoding="utf-8")
    (root / "artifacts" / "report.md").write_text("report\n", encoding="utf-8")
    with sqlite3.connect(root / "seraph.db") as database:
        database.execute("CREATE TABLE records (id TEXT PRIMARY KEY, value TEXT NOT NULL)")
        database.execute("INSERT INTO records VALUES ('r1', 'database-value')")
    return root


def _env(root: Path) -> dict[str, str]:
    return {
        "BACKEND_DATA_PATH_PROD": str(root),
        "WORKSPACE_DIR": str(root),
        "DEPLOYMENT_ENVIRONMENT": "production",
    }


def test_production_resolution_binds_only_the_configured_host_root(tmp_path):
    root = _workspace(tmp_path)
    values = _env(root)
    values["BACKEND_DATA_PATH_PROD"] = str(root.relative_to(tmp_path))
    workspace = resolve_production_workspace(values, base_dir=tmp_path)

    assert workspace.host_root == root
    assert workspace.container_root == Path("/app/data")
    assert workspace.backup_root == tmp_path / "production-data.backups"
    assert workspace.restore_staging_root == tmp_path / "production-data.restore-staging"
    receipt = workspace.receipt()
    assert receipt["canonical_container_mount"] == "/app/data"
    assert receipt["active_root_is_host_bind"] is False
    assert receipt["host_bind_identity"] == "configured_path_and_stat_digest"
    assert receipt["host_bind_identity_digest"] == workspace.bind_identity_digest
    assert receipt["sidecars_are_active_roots"] is False
    assert receipt["database_operator_contracts"]["work_board_routine_binding"]["table_name"] == "work_board_routine_bindings"
    assert receipt["database_operator_contracts"]["work_board_routine_binding"]["present"] is None
    assert str(root) not in json.dumps(receipt, sort_keys=True)


def test_production_resolution_rejects_missing_or_duplicate_owner(tmp_path):
    root = _workspace(tmp_path)
    with pytest.raises(ProductionWorkspaceConfigurationError):
        resolve_production_workspace({"WORKSPACE_DIR": str(root)}, base_dir=tmp_path)

    other = _workspace(tmp_path / "other")
    values = _env(root)
    values["WORKSPACE_DIR"] = str(other)
    with pytest.raises(ProductionWorkspaceError, match="different roots"):
        resolve_production_workspace(values, base_dir=tmp_path)

    linked = tmp_path / "linked-data"
    linked.symlink_to(root, target_is_directory=True)
    values = _env(linked)
    values.pop("WORKSPACE_DIR")
    with pytest.raises(ProductionWorkspaceConfigurationError):
        resolve_production_workspace(values, base_dir=tmp_path)


def test_container_mount_requires_exact_app_data_and_safe_directory(tmp_path):
    mount = tmp_path / "mounted"
    mount.mkdir()
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        "1 2 0:3 / /app/data rw,nosuid,nodev - ext4 /dev/test rw\n",
        encoding="utf-8",
    )
    values = {
        "WORKSPACE_DIR": "/app/data",
        "BACKEND_DATA_PATH_PROD": str(mount),
        "SERAPH_PRODUCTION_MOUNT_SOURCE": "/dev/test",
        "SERAPH_PRODUCTION_BIND_IDENTITY": ProductionWorkspace(host_root=mount).bind_identity_digest,
    }
    assert validate_container_workspace_mount(
        values,
        mounted_root=mount,
        mountinfo=mountinfo,
    )["canonical_mount"] is True

    with pytest.raises(ProductionWorkspaceMountError, match="identity is required"):
        validate_container_workspace_mount(
            {"WORKSPACE_DIR": "/app/data", "BACKEND_DATA_PATH_PROD": str(mount)},
            mounted_root=mount,
            mountinfo=mountinfo,
        )

    with pytest.raises(ProductionWorkspaceMountError, match="dedicated bind mount evidence"):
        validate_container_workspace_mount(
            {
                "WORKSPACE_DIR": "/app/data",
                "BACKEND_DATA_PATH_PROD": str(mount),
                "SERAPH_PRODUCTION_MOUNT_SOURCE": "/dev/wrong",
                "SERAPH_PRODUCTION_BIND_IDENTITY": ProductionWorkspace(host_root=mount).bind_identity_digest,
            },
            mounted_root=mount,
            mountinfo=mountinfo,
        )

    with pytest.raises(ProductionWorkspaceMountError):
        validate_container_workspace_mount({"WORKSPACE_DIR": str(mount)}, mounted_root=mount)

    link = tmp_path / "mount-link"
    link.symlink_to(mount, target_is_directory=True)
    with pytest.raises(ProductionWorkspaceMountError):
        validate_container_workspace_mount(
            {
                "WORKSPACE_DIR": "/app/data",
                "SERAPH_PRODUCTION_MOUNT_SOURCE": "/dev/test",
                "BACKEND_DATA_PATH_PROD": str(mount),
                "SERAPH_PRODUCTION_BIND_IDENTITY": ProductionWorkspace(host_root=mount).bind_identity_digest,
            },
            mounted_root=link,
            mountinfo=mountinfo,
        )

    with pytest.raises(ProductionWorkspaceMountError):
        validate_container_workspace_mount(
            {
                "WORKSPACE_DIR": "/app/data",
                "BACKEND_DATA_PATH_PROD": str(mount),
                "SERAPH_PRODUCTION_MOUNT_SOURCE": "/dev/test",
                "SERAPH_PRODUCTION_BIND_IDENTITY": ProductionWorkspace(host_root=mount).bind_identity_digest,
            },
            mounted_root=mount,
            mountinfo=tmp_path / "missing",
        )


def test_container_mount_identity_cannot_be_reused_for_a_different_directory(tmp_path):
    mount = tmp_path / "mounted"
    mount.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        "1 2 0:3 / /app/data rw,nosuid,nodev - ext4 /dev/test rw\n",
        encoding="utf-8",
    )
    values = {
        "WORKSPACE_DIR": "/app/data",
        "BACKEND_DATA_PATH_PROD": str(mount),
        "SERAPH_PRODUCTION_MOUNT_SOURCE": "/dev/test",
        "SERAPH_PRODUCTION_BIND_IDENTITY": ProductionWorkspace(host_root=other).bind_identity_digest,
    }
    with pytest.raises(ProductionWorkspaceMountError, match="does not match"):
        validate_container_workspace_mount(values, mounted_root=mount, mountinfo=mountinfo)


def test_maintenance_fence_rejects_duplicate_owner(tmp_path):
    root = _workspace(tmp_path)
    workspace = resolve_production_workspace(_env(root), base_dir=tmp_path)
    with maintenance_fence(workspace):
        with pytest.raises(DuplicateWorkspaceOwnerError):
            with maintenance_fence(workspace):
                pass


def test_production_lifecycle_requires_maintenance_fence(tmp_path):
    root = _workspace(tmp_path)
    registry = canonical_workspace_registry(root)
    with pytest.raises(WorkspaceLifecycleError, match="maintenance fence"):
        backup_workspace(root, registry=registry)


def test_runtime_owner_blocks_maintenance_until_backend_releases_bind(tmp_path):
    root = _workspace(tmp_path)
    workspace = resolve_production_workspace(_env(root), base_dir=tmp_path)
    with runtime_workspace_owner(root):
        with pytest.raises(DuplicateWorkspaceOwnerError):
            with maintenance_fence(workspace):
                pass
    with maintenance_fence(workspace):
        pass


def test_managed_lifecycle_is_fenced_across_processes(tmp_path):
    """A second process cannot begin a lifecycle operation under the owner lease."""
    root = _workspace(tmp_path)
    environment = os.environ.copy()
    environment.update(_env(root))
    environment["PYTHONPATH"] = str(ROOT / "backend")
    holder_code = """
import sys
from pathlib import Path
from src.workspace import maintenance_fence, resolve_production_workspace

root = Path(sys.argv[1])
workspace = resolve_production_workspace(
    {
        "BACKEND_DATA_PATH_PROD": str(root),
        "WORKSPACE_DIR": str(root),
    },
    base_dir=root.parent,
)
with maintenance_fence(workspace):
    print("owner-ready", flush=True)
    sys.stdin.read(1)
"""
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(root)],
        env=environment,
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "owner-ready"
        blocked = subprocess.run(
            [sys.executable, str(CLI), "--base-dir", str(tmp_path), "backup"],
            env=environment,
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert blocked.returncode == 78
        receipt = json.loads(blocked.stdout)
        assert receipt["reason_code"] == "production_workspace_owner_busy"
        assert "SECRET-SENTINEL" not in blocked.stdout
    finally:
        if holder.stdin is not None:
            holder.stdin.write("x")
            holder.stdin.close()
        holder.wait(timeout=10)
        try:
            if holder.returncode != 0:
                assert holder.stderr is not None
                raise AssertionError(holder.stderr.read())
        finally:
            # Release the holder's output pipes (#1218).
            for stream in (holder.stdout, holder.stderr):
                if stream is not None:
                    stream.close()


def test_managed_cli_backup_restore_is_redacted_and_staged(tmp_path):
    root = _workspace(tmp_path)
    environment = os.environ.copy()
    environment.update(_env(root))
    environment["PYTHONPATH"] = str(ROOT / "backend")
    # #1141: a live daemon status file and a crash-left settings temp neither
    # block the backup nor make it unrestorable.
    (root / "daemon-status.json").write_text("{}", encoding="utf-8")
    (root / "background-inference-settings.tmp").write_text("{}", encoding="utf-8")

    backup = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "backup", "--archive", "roundtrip.zip"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert backup.returncode == 0, backup.stderr
    backup_receipt = json.loads(backup.stdout)
    assert backup_receipt["status"] == "created"
    assert backup_receipt["secret_values_included"] is False
    assert "SECRET-SENTINEL" not in backup.stdout
    archive = Path(backup_receipt["archive_path"])
    assert archive.parent == workspace_backup_dir_for(root)
    assert "SECRET-SENTINEL" not in archive.read_bytes().decode("latin1")

    (root / "soul.md").write_text("changed\n", encoding="utf-8")
    restore = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "restore", "--archive", str(archive), "--confirm"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert restore.returncode == 0, restore.stderr
    restore_receipt = json.loads(restore.stdout)
    assert restore_receipt["status"] == "restored"
    assert restore_receipt["bind_identity_refresh"]["status"] == "ready"
    assert restore_receipt["bind_identity_refresh"]["bind_identity"] == ProductionWorkspace(
        host_root=root
    ).bind_identity_digest
    assert (root / "soul.md").read_text(encoding="utf-8") == "canonical\n"


def test_managed_restore_hands_off_owner_lock_inode(tmp_path):
    root = _workspace(tmp_path)
    environment = os.environ.copy()
    environment.update(_env(root))
    environment["PYTHONPATH"] = str(ROOT / "backend")

    backup = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "backup", "--archive", "lock.zip"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert backup.returncode == 0, backup.stderr
    lock = root / ".seraph-workspace-maintenance.lock"
    before = lock.stat()
    restore = subprocess.run(
        [
            sys.executable,
            str(CLI),
            "--base-dir",
            str(tmp_path),
            "restore",
            "--archive",
            json.loads(backup.stdout)["archive_path"],
            "--confirm",
        ],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert restore.returncode == 0, restore.stderr
    after = lock.stat()
    assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
    assert after.st_nlink >= 2


def test_managed_backup_rejects_missing_required_canonical_path(tmp_path):
    root = _workspace(tmp_path)
    (root / "soul.md").unlink()
    environment = os.environ.copy()
    environment.update(_env(root))
    environment["PYTHONPATH"] = str(ROOT / "backend")
    blocked = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "backup"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert blocked.returncode == 78
    assert json.loads(blocked.stdout)["reason_code"] == "workspace_state_invalid"
    assert not workspace_backup_dir_for(root).exists()


def test_rollback_reconciliation_preserves_existing_safety_row(tmp_path, monkeypatch):
    from src.workspace.production import prepare_lifecycle_directory

    root = _workspace(tmp_path)
    monkeypatch.setenv("SERAPH_WORKSPACE_LIFECYCLE_PATH", str(tmp_path / "deployment-lifecycle"))
    prepare_lifecycle_directory(ProductionWorkspace(host_root=root))
    target = tmp_path / "rollback-target"
    target.mkdir()
    with sqlite3.connect(root / "seraph.db") as database:
        database.executescript(
            """
            CREATE TABLE tombstones (id TEXT PRIMARY KEY, reason TEXT NOT NULL);
            INSERT INTO tombstones VALUES ('same', 'archive');
            INSERT INTO tombstones VALUES ('source-only', 'source');
            """
        )
    with sqlite3.connect(target / "seraph.db") as database:
        database.executescript(
            """
            CREATE TABLE tombstones (id TEXT PRIMARY KEY, reason TEXT NOT NULL);
            INSERT INTO tombstones VALUES ('same', 'newer');
            """
        )
    registry = canonical_workspace_registry(root)
    workspace = resolve_production_workspace(
        {**_env(root), "SERAPH_WORKSPACE_LIFECYCLE_PATH": str(tmp_path / "deployment-lifecycle")},
        base_dir=tmp_path,
    )
    assert read_lifecycle_receipt(workspace)["deployment_binding"]["root_path_digest"] == workspace.identity_digest
    with maintenance_fence(workspace):
        receipt = reconcile_production_rollback(
            active=root,
            target=target,
            registry=registry,
        )
    with sqlite3.connect(target / "seraph.db") as database:
        assert database.execute(
            "SELECT reason FROM tombstones WHERE id = 'same'"
        ).fetchone()[0] == "newer"
        assert database.execute(
            "SELECT reason FROM tombstones WHERE id = 'source-only'"
        ).fetchone()[0] == "source"
    assert receipt["rows_merged"]["tombstones"] == 1
    assert receipt["rows_preserved"]["tombstones"] == 1


_GITHUB_ACTIVITY_SOURCES = """
CREATE TABLE github_activity_sources (
    id TEXT PRIMARY KEY, owner_identity_id TEXT, state TEXT, stopped_reason TEXT, revision INTEGER
);
INSERT INTO github_activity_sources VALUES ('on', 'identity-a', 'active', NULL, 3);
INSERT INTO github_activity_sources VALUES ('off', 'identity-b', 'revoked', NULL, 5);
INSERT INTO github_activity_sources VALUES ('changed', 'identity-c', 'stopped', 'gh_login_changed', 2);
"""


def _github_activity_rows(database_path: Path) -> dict[str, tuple]:
    with sqlite3.connect(database_path) as database:
        return {
            row[0]: tuple(row[1:])
            for row in database.execute("SELECT id, state, stopped_reason, revision FROM github_activity_sources")
        }


_GITHUB_ACTIVITY_AFTER = {
    "on": ("stopped", "workspace_restored", 4),
    "off": ("revoked", None, 5),
    "changed": ("stopped", "gh_login_changed", 2),
}


def test_managed_restore_stops_the_github_activity_source(tmp_path):
    """#1270 item 1: reconcile_production_restore itself stops an active local-gh source."""
    root = _workspace(tmp_path)
    with sqlite3.connect(root / "seraph.db") as database:
        database.executescript(_GITHUB_ACTIVITY_SOURCES)
    environment = os.environ.copy()
    environment.update(_env(root))
    environment["PYTHONPATH"] = str(ROOT / "backend")

    def managed(*args: str) -> dict:
        result = subprocess.run(
            [sys.executable, str(CLI), "--base-dir", str(tmp_path), *args],
            env=environment, cwd=ROOT, capture_output=True, text=True, check=False,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    archive = managed("backup", "--archive", "github-activity.zip")["archive_path"]
    receipt = managed("restore", "--archive", archive, "--confirm")
    authority = receipt["stage_receipt"]["restore_reconciliation"]["authority_invalidation"]
    assert authority["github_activity_sources_stopped"] == 1
    assert _github_activity_rows(root / "seraph.db") == _GITHUB_ACTIVITY_AFTER


def test_rollback_reconciliation_stops_the_github_activity_source(tmp_path, monkeypatch):
    """#1270 item 1: the retained generation predates the restore; rollback stops its source too."""
    from src.workspace.production import prepare_lifecycle_directory

    root = _workspace(tmp_path)
    monkeypatch.setenv("SERAPH_WORKSPACE_LIFECYCLE_PATH", str(tmp_path / "deployment-lifecycle"))
    prepare_lifecycle_directory(ProductionWorkspace(host_root=root))
    target = tmp_path / "rollback-target"
    target.mkdir()
    with sqlite3.connect(target / "seraph.db") as database:
        database.executescript(_GITHUB_ACTIVITY_SOURCES)
    workspace = resolve_production_workspace(
        {**_env(root), "SERAPH_WORKSPACE_LIFECYCLE_PATH": str(tmp_path / "deployment-lifecycle")},
        base_dir=tmp_path,
    )
    with maintenance_fence(workspace):
        receipt = reconcile_production_rollback(
            active=root, target=target, registry=canonical_workspace_registry(root),
        )
    assert receipt["github_activity_sources_stopped"] == 1
    assert _github_activity_rows(target / "seraph.db") == _GITHUB_ACTIVITY_AFTER


def test_managed_status_blocks_replaced_root_identity(tmp_path):
    root = _workspace(tmp_path)
    environment = os.environ.copy()
    environment.update(_env(root))
    environment["PYTHONPATH"] = str(ROOT / "backend")
    backup = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "backup"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert backup.returncode == 0, backup.stderr
    root.rename(tmp_path / "replaced-production-data")
    _workspace(tmp_path)
    status = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "status"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert status.returncode == 0
    payload = json.loads(status.stdout)
    assert payload["status"] == "blocked"
    assert payload["reason_code"] == "production_workspace_root_changed"
    assert payload["root_identity_match"] is False


def test_managed_cli_identity_is_redacted_and_reproducible(tmp_path):
    root = _workspace(tmp_path)
    environment = os.environ.copy()
    environment.update(_env(root))
    environment["PYTHONPATH"] = str(ROOT / "backend")
    identity = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "identity"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert identity.returncode == 0, identity.stderr
    receipt = json.loads(identity.stdout)
    assert receipt["status"] == "ready"
    assert receipt["bind_identity"] == ProductionWorkspace(host_root=root).bind_identity_digest
    assert str(root) not in identity.stdout
    assert receipt["secret_values_included"] is False


def test_managed_restore_invalidates_authority_sessions_and_optional_tokens(tmp_path):
    root = _workspace(tmp_path)
    (root / "google_calendar_token.json").write_text("OPTIONAL-TOKEN\n", encoding="utf-8")
    with sqlite3.connect(root / "seraph.db") as database:
        database.execute(
            "CREATE TABLE operator_sessions (id TEXT PRIMARY KEY, revoked_at TEXT)"
        )
        database.execute("INSERT INTO operator_sessions VALUES ('session-1', NULL)")
        database.execute(
            "CREATE TABLE production_workflow_authority_states "
            "(id TEXT PRIMARY KEY, workflow_phase TEXT, safe_replay_decision TEXT, "
            "blocked_replay_reason TEXT)"
        )
        database.execute(
            "INSERT INTO production_workflow_authority_states VALUES "
            "('run-1', 'running', 'unsafe', NULL)"
        )
    environment = os.environ.copy()
    environment.update(_env(root))
    environment["PYTHONPATH"] = str(ROOT / "backend")
    backup = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "backup", "--archive", "auth.zip"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert backup.returncode == 0, backup.stderr
    archive = Path(json.loads(backup.stdout)["archive_path"])
    restore = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "restore", "--archive", str(archive), "--confirm"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert restore.returncode == 0, restore.stderr
    receipt = json.loads(restore.stdout)
    reconciliation = receipt["stage_receipt"]["restore_reconciliation"]
    assert reconciliation["status"] == "ready"
    assert reconciliation["authority_invalidation"]["operator_sessions_invalidated"] == 1
    assert reconciliation["authority_invalidation"]["workflow_authority_rows_blocked"] == 1
    assert reconciliation["token_invalidation"]["optional_credentials_invalidated"] == [
        "google_calendar_token.json"
    ]
    with sqlite3.connect(root / "seraph.db") as database:
        assert database.execute(
            "SELECT revoked_at FROM operator_sessions WHERE id = 'session-1'"
        ).fetchone()[0]
        assert database.execute(
            "SELECT workflow_phase, safe_replay_decision, blocked_replay_reason "
            "FROM production_workflow_authority_states WHERE id = 'run-1'"
        ).fetchone() == (
            "blocked",
            "unsafe",
            "workspace_restore_requires_reconciliation",
        )
    assert not (root / "google_calendar_token.json").exists()


def test_managed_restore_blocks_when_a_stored_derived_index_needs_rebuild(tmp_path):
    root = _workspace(tmp_path)
    (root / "lance").mkdir()
    (root / "lance" / "index.bin").write_bytes(b"derived-index")
    environment = os.environ.copy()
    environment.update(_env(root))
    environment["PYTHONPATH"] = str(ROOT / "backend")
    backup = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "backup", "--archive", "derived.zip"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert backup.returncode == 0, backup.stderr
    archive = json.loads(backup.stdout)["archive_path"]
    restore = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "restore", "--archive", archive, "--confirm"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert restore.returncode == 78
    assert json.loads(restore.stdout)["reason_code"] == "production_workspace_reconciliation_required"
    assert (root / "lance" / "index.bin").read_bytes() == b"derived-index"



def test_managed_restore_succeeds_with_the_background_inference_status_file(tmp_path):
    """#1020: the runtime-written status file (and a stray .tmp) never blocks a restore."""
    root = _workspace(tmp_path)
    (root / "background-inference-status.json").write_text('{"schema_version": 1, "jobs": {}}')
    (root / "background-inference-status.tmp").write_text("{")
    environment = os.environ.copy()
    environment.update(_env(root))
    environment["PYTHONPATH"] = str(ROOT / "backend")
    backup = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "backup", "--archive", "status.zip"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert backup.returncode == 0, backup.stderr
    archive = json.loads(backup.stdout)["archive_path"]
    restore = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "restore", "--archive", archive, "--confirm"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert restore.returncode == 0, restore.stdout + restore.stderr
    assert json.loads(restore.stdout)["stage_receipt"]["restore_reconciliation"]["status"] == "ready"

def test_managed_backup_and_restore_accept_the_near_tee_state_files(tmp_path):
    """#1180: the NEAR TEE catalog stores are cache, the credential binding canonical.

    Undeclared, any workspace that had run a catalog check failed every backup
    with unknown_workspace_path. As cache it is never archived, so a restored
    workspace holds no receipt and the slot fails closed until re-checked.
    """
    root = _workspace(tmp_path)
    (root / "near-tee-catalog-receipts.json").write_text('{"schema_version": "x", "receipts": {}}')
    (root / "near-tee-catalog-observations.json").write_text('{"schema_version": "x", "observations": {}}')
    binding = '{"bound_since": 1.0, "fingerprint": "0123456789ab", "schema_version": "x"}'
    (root / "near-tee-credential-binding.json").write_text(binding)
    # #1186: a crash mid-write leaves each writer's ``.<name>.<pid>.tmp``
    # staging file behind; declared cache, it neither blocks nor is archived.
    staging = [f".{name}.4242.tmp" for name in ("near-tee-catalog-receipts.json",
               "near-tee-catalog-observations.json", "near-tee-credential-binding.json")]
    for name in staging:
        (root / name).write_text("{")
    environment = os.environ.copy()
    environment.update(_env(root))
    environment["PYTHONPATH"] = str(ROOT / "backend")
    backup = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "backup", "--archive", "near-catalog.zip"],
        env=environment, cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert backup.returncode == 0, backup.stdout + backup.stderr
    archive = json.loads(backup.stdout)["archive_path"]
    import zipfile
    with zipfile.ZipFile(archive) as bundle:
        names = bundle.namelist()
        assert not any(name.endswith(("near-tee-catalog-receipts.json", "near-tee-catalog-observations.json"))
                       for name in names)
        # The credential binding pairs with the archived proofs in seraph.db.
        assert any(name.endswith("near-tee-credential-binding.json") for name in names)
        assert not any(name.endswith(".tmp") for name in names), names
    restore = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "restore", "--archive", archive, "--confirm"],
        env=environment, cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert restore.returncode == 0, restore.stdout + restore.stderr
    assert (root / "near-tee-credential-binding.json").read_text() == binding


def test_manage_prod_commands_use_host_bind_and_never_start_compose(tmp_path):
    root = _workspace(tmp_path)
    env_file = ROOT / ".env.prod"
    assert not env_file.exists()
    env_file.write_text(
        "\n".join(
            (
                "DEPLOYMENT_ENVIRONMENT=production",
                f"BACKEND_DATA_PATH_PROD={root}",
                f"WORKSPACE_DIR={root}",
            )
        )
        + "\n",
        encoding="utf-8",
    )
    try:
        backup = subprocess.run(
            ["bash", "manage.sh", "-e", "prod", "backup", "--archive", "managed.zip"],
            env={**os.environ, "PATH": os.environ["PATH"]},
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert backup.returncode == 0, backup.stderr
        receipt = json.loads(backup.stdout)
        archive = Path(receipt["archive_path"])
        assert archive == root.parent / f"{root.name}.backups" / "managed.zip"
        assert receipt["workspace_ownership"]["canonical_container_mount"] == "/app/data"
    finally:
        env_file.unlink(missing_ok=True)


def test_managed_cli_restore_rejects_corrupt_archive_and_confirmation_gap(tmp_path):
    root = _workspace(tmp_path)
    environment = os.environ.copy()
    environment.update(_env(root))
    environment["PYTHONPATH"] = str(ROOT / "backend")
    corrupt = tmp_path / "corrupt.zip"
    corrupt.write_bytes(b"not-a-zip")

    missing_confirmation = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "restore", "--archive", str(corrupt)],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing_confirmation.returncode == 78
    assert json.loads(missing_confirmation.stdout)["reason_code"] == "workspace_state_invalid"

    blocked = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "restore", "--archive", str(corrupt), "--confirm"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert blocked.returncode == 78
    assert json.loads(blocked.stdout)["reason_code"] == "invalid_workspace_archive"

    status_after_block = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "status"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert status_after_block.returncode == 0
    assert json.loads(status_after_block.stdout)["status"] == "blocked"


def test_managed_status_and_rollback_are_durable_and_operator_visible(tmp_path):
    root = _workspace(tmp_path)
    environment = os.environ.copy()
    environment.update(_env(root))
    environment["PYTHONPATH"] = str(ROOT / "backend")
    backup = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "backup", "--archive", "status.zip"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert backup.returncode == 0, backup.stderr
    status = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "status"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert status.returncode == 0, status.stderr
    status_receipt = json.loads(status.stdout)
    assert status_receipt["status"] == "ready"
    assert status_receipt["last_result"]["operation"] == "backup"
    assert status_receipt["rollback_available"] is False

    archive = Path(json.loads(backup.stdout)["archive_path"])
    (root / "soul.md").write_text("before-restore\n", encoding="utf-8")
    restored = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "restore", "--archive", str(archive), "--confirm"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert restored.returncode == 0, restored.stderr
    restore_id = json.loads(restored.stdout)["restore_id"]
    assert (root / "soul.md").read_text(encoding="utf-8") == "canonical\n"
    rollback = subprocess.run(
        [
            sys.executable,
            str(CLI),
            "--base-dir",
            str(tmp_path),
            "rollback",
            "--restore-id",
            restore_id,
            "--confirm",
        ],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rollback.returncode == 0, rollback.stderr
    assert json.loads(rollback.stdout)["status"] == "rolled_back"
    assert (root / "soul.md").read_text(encoding="utf-8") == "before-restore\n"
    durable = read_lifecycle_receipt(resolve_production_workspace(_env(root), base_dir=tmp_path))
    assert durable is not None
    assert durable["operation"] == "rollback"


def test_managed_restore_rejects_relative_archive_escape(tmp_path):
    root = _workspace(tmp_path)
    environment = os.environ.copy()
    environment.update(_env(root))
    environment["PYTHONPATH"] = str(ROOT / "backend")
    blocked = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "restore", "--archive", "../outside.zip", "--confirm"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert blocked.returncode == 78
    assert blocked.stdout


def test_managed_cli_blocks_unknown_entries_and_missing_secret(tmp_path):
    root = _workspace(tmp_path)
    environment = os.environ.copy()
    environment.update(_env(root))
    environment["PYTHONPATH"] = str(ROOT / "backend")

    (root / "unexpected.txt").write_text("do not archive\n", encoding="utf-8")
    blocked = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "backup"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert blocked.returncode == 78
    assert json.loads(blocked.stdout)["reason_code"] == "workspace_state_invalid"
    (root / "unexpected.txt").unlink()
    (root / ".vault-key").unlink()
    blocked = subprocess.run(
        [sys.executable, str(CLI), "--base-dir", str(tmp_path), "backup"],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert blocked.returncode == 78
    assert json.loads(blocked.stdout)["reason_code"] == "workspace_state_invalid"
    assert "SECRET-SENTINEL" not in blocked.stdout


def test_isolated_backup_restore_restart_and_rollback_drill_preserves_state(tmp_path):
    """Exercise the managed path with representative durable state and readback."""
    root = _workspace(tmp_path)
    (root / "google_calendar_token.json").write_text("OPTIONAL-TOKEN\n", encoding="utf-8")
    with sqlite3.connect(root / "seraph.db") as database:
        database.executescript(
            """
            CREATE TABLE goals (id TEXT PRIMARY KEY, title TEXT NOT NULL);
            CREATE TABLE memory_items (id TEXT PRIMARY KEY, body TEXT NOT NULL);
            CREATE TABLE artifact_registry (artifact_id TEXT PRIMARY KEY, logical_path TEXT NOT NULL);
            CREATE TABLE tombstones (id TEXT PRIMARY KEY, reason TEXT NOT NULL);
            CREATE TABLE revocations (id TEXT PRIMARY KEY, revoked_at TEXT NOT NULL);
            CREATE TABLE config_versions (id TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE cost_liabilities (id TEXT PRIMARY KEY, amount INTEGER NOT NULL);
            CREATE TABLE operator_sessions (id TEXT PRIMARY KEY, revoked_at TEXT);
            CREATE TABLE production_workflow_authority_states (
                id TEXT PRIMARY KEY,
                workflow_phase TEXT,
                safe_replay_decision TEXT,
                blocked_replay_reason TEXT
            );
            INSERT INTO goals VALUES ('goal-1', 'recover the workspace');
            INSERT INTO memory_items VALUES ('memory-1', 'durable memory');
            INSERT INTO artifact_registry VALUES ('artifact-1', 'artifacts/report.md');
            INSERT INTO tombstones VALUES ('tombstone-1', 'operator deleted item');
            INSERT INTO revocations VALUES ('grant-1', '2026-09-01T00:00:00Z');
            INSERT INTO config_versions VALUES ('config-1', 'v1');
            INSERT INTO cost_liabilities VALUES ('liability-1', 17);
            INSERT INTO operator_sessions VALUES ('session-1', NULL);
            INSERT INTO production_workflow_authority_states VALUES
                ('run-1', 'running', 'unsafe', NULL);
            """
        )
    environment = os.environ.copy()
    environment.update(_env(root))
    environment["PYTHONPATH"] = str(ROOT / "backend")

    def run(*arguments: str) -> dict[str, object]:
        completed = subprocess.run(
            [sys.executable, str(CLI), "--base-dir", str(tmp_path), *arguments],
            env=environment,
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr or completed.stdout
        assert "SECRET-SENTINEL" not in completed.stdout
        assert "OPTIONAL-TOKEN" not in completed.stdout
        return json.loads(completed.stdout)

    def digest(path: Path) -> str:
        import hashlib

        return hashlib.sha256(path.read_bytes()).hexdigest()

    source_hashes = {
        "soul": digest(root / "soul.md"),
        "report": digest(root / "artifacts" / "report.md"),
    }
    with sqlite3.connect(root / "seraph.db") as database:
        source_counts = {
            table: int(database.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in (
                "goals",
                "memory_items",
                "artifact_registry",
                "tombstones",
                "revocations",
                "config_versions",
                "cost_liabilities",
            )
        }
        artifact_ids = [
            row[0]
            for row in database.execute(
                "SELECT artifact_id FROM artifact_registry ORDER BY artifact_id"
            ).fetchall()
        ]

    backup = run("backup", "--archive", "isolated-drill.zip")
    archive = Path(str(backup["archive_path"]))
    assert backup["member_count"] > 0
    assert archive.exists()
    assert "OPTIONAL-TOKEN" not in archive.read_bytes().decode("latin1")

    (root / "soul.md").write_text("mutated soul\n", encoding="utf-8")
    (root / "artifacts" / "report.md").write_text("mutated report\n", encoding="utf-8")
    with sqlite3.connect(root / "seraph.db") as database:
        database.execute("UPDATE records SET value = 'mutated' WHERE id = 'r1'")
        database.execute("DELETE FROM tombstones WHERE id = 'tombstone-1'")
        database.execute("DELETE FROM revocations WHERE id = 'grant-1'")
        database.execute("DELETE FROM config_versions WHERE id = 'config-1'")
        database.execute("DELETE FROM cost_liabilities WHERE id = 'liability-1'")
        database.execute(
            "INSERT INTO artifact_registry VALUES ('artifact-mutated', 'artifacts/report.md')"
        )

    restored = run("restore", "--archive", str(archive), "--confirm")
    restore_id = str(restored["restore_id"])
    assert restored["stage_receipt"]["database_verified"] is True
    assert restored["stage_receipt"]["restore_reconciliation"]["status"] == "ready"
    assert digest(root / "soul.md") == source_hashes["soul"]
    assert digest(root / "artifacts" / "report.md") == source_hashes["report"]
    with sqlite3.connect(root / "seraph.db") as database:
        assert {
            table: int(database.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in source_counts
        } == source_counts
        assert [
            row[0]
            for row in database.execute(
                "SELECT artifact_id FROM artifact_registry ORDER BY artifact_id"
            ).fetchall()
        ] == artifact_ids
        assert database.execute(
            "SELECT revoked_at FROM operator_sessions WHERE id = 'session-1'"
        ).fetchone()[0]
        assert database.execute(
            "SELECT workflow_phase FROM production_workflow_authority_states WHERE id = 'run-1'"
        ).fetchone()[0] == "blocked"
    assert not (root / "google_calendar_token.json").exists()

    restarted_status = run("status")
    assert restarted_status["status"] == "ready"
    assert restarted_status["last_result"]["operation"] == "restore"

    rolled_back = run("rollback", "--restore-id", restore_id, "--confirm")
    assert rolled_back["status"] == "rolled_back"
    assert rolled_back["rollback_reconciliation"]["status"] == "ready"
    assert (root / "soul.md").read_text(encoding="utf-8") == "mutated soul\n"
    assert (root / "artifacts" / "report.md").read_text(encoding="utf-8") == "mutated report\n"
    with sqlite3.connect(root / "seraph.db") as database:
        assert database.execute("SELECT value FROM records WHERE id = 'r1'").fetchone()[0] == "mutated"
        assert database.execute("SELECT COUNT(*) FROM tombstones WHERE id = 'tombstone-1'").fetchone()[0] == 1
        assert database.execute("SELECT COUNT(*) FROM revocations WHERE id = 'grant-1'").fetchone()[0] == 1
        assert database.execute("SELECT COUNT(*) FROM config_versions WHERE id = 'config-1'").fetchone()[0] == 1
        assert database.execute("SELECT COUNT(*) FROM cost_liabilities WHERE id = 'liability-1'").fetchone()[0] == 1
        assert database.execute(
            "SELECT revoked_at FROM operator_sessions WHERE id = 'session-1'"
        ).fetchone()[0]
        assert database.execute(
            "SELECT workflow_phase FROM production_workflow_authority_states WHERE id = 'run-1'"
        ).fetchone()[0] == "blocked"
    assert not (root / "google_calendar_token.json").exists()


def workspace_backup_dir_for(root: Path) -> Path:
    return root.parent / f"{root.name}.backups"


def _cli(tmp_path, environment, *arguments):
    completed = subprocess.run([sys.executable, str(CLI), "--base-dir", str(tmp_path), *arguments],
        env=environment, cwd=ROOT, capture_output=True, text=True, check=False)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return json.loads(completed.stdout)


def test_background_inference_toggles_survive_backup_and_restore(tmp_path, monkeypatch):
    from config.settings import settings
    from src.scheduler import background_inference
    root = _workspace(tmp_path)
    monkeypatch.setattr(settings, "workspace_dir", str(root))
    environment = {**os.environ, **_env(root), "PYTHONPATH": str(ROOT / "backend")}

    # An archive taken before any toggle exists still restores, with defaults.
    before = _cli(tmp_path, environment, "backup", "--archive", "before-toggles.zip")
    background_inference.write_background_inference_settings({"strategist_tick": False})
    archive = _cli(tmp_path, environment, "backup", "--archive", "with-toggles.zip")
    entries = {entry["logical_path"]: entry for entry in canonical_workspace_registry(root).build_manifest()["entries"]}
    assert entries["background-inference-settings.json"]["state_class"] == "canonical"

    background_inference.write_background_inference_settings({"strategist_tick": True, "daily_briefing": False})
    _cli(tmp_path, environment, "restore", "--archive", archive["archive_path"], "--confirm")
    restored, error = background_inference.read_background_inference_settings()
    assert error is None
    assert restored["strategist_tick"] is False and restored["daily_briefing"] is True

    _cli(tmp_path, environment, "restore", "--archive", before["archive_path"], "--confirm")
    assert not background_inference.background_inference_settings_path().exists()
    defaults, error = background_inference.read_background_inference_settings()
    assert error is None and all(defaults.values())


@pytest.mark.parametrize("writer", ["extension-lock", "evolution-state", "near-catalog-receipts",
                                    "near-catalog-observations", "near-credential-binding"])
def test_runtime_workspace_writers_never_block_backup_or_restore(tmp_path, monkeypatch, writer):
    from config.settings import settings
    from src.workspace.state_registry import production_workspace_inventory
    root = _workspace(tmp_path)
    monkeypatch.setattr(settings, "workspace_dir", str(root))
    environment = {**os.environ, **_env(root), "PYTHONPATH": str(ROOT / "backend")}
    if writer == "extension-lock":
        from src.api.extensions import _extension_effect_guard
        with _extension_effect_guard():
            pass
        assert (root / ".seraph-extension-lifecycle.lock").exists()
    elif writer.startswith("near-"):
        # The real NEAR TEE writers (#1178/#1180), through their own staging.
        from src.model_fabric import near_tee_catalog
        from src.model_fabric.configuration import record_near_tee_credential_binding
        if writer == "near-catalog-receipts":
            near_tee_catalog.write_catalog_receipts({})
            assert (root / "near-tee-catalog-receipts.json").exists()
        elif writer == "near-catalog-observations":
            near_tee_catalog.write_catalog_observations({})
            assert (root / "near-tee-catalog-observations.json").exists()
        else:
            record_near_tee_credential_binding("0123456789ab", now=1.0)
            assert (root / "near-tee-credential-binding.json").exists()
        assert not list(root.glob(".near-tee-*.tmp"))  # staging never survives a write
    else:
        from src.evolution.runtime import EvolutionRuntime
        runtime = EvolutionRuntime(EvolutionRuntime.default_path(root))
        with runtime._locked():
            runtime.state_path.write_text('{"schema_version": 1, "proposals": {}}\n', encoding="utf-8")
        assert (root / "evolution" / "runtime-state.json").exists()
    assert production_workspace_inventory(root)["status"] != "blocked"
    archive = _cli(tmp_path, environment, "backup", "--archive", f"{writer}.zip")
    if writer == "evolution-state":
        (root / "evolution" / "runtime-state.json").write_text("changed\n", encoding="utf-8")
    _cli(tmp_path, environment, "restore", "--archive", archive["archive_path"], "--confirm")
    if writer == "evolution-state":
        # Operator evolution state is canonical and round-trips.
        assert (root / "evolution" / "runtime-state.json").read_text(encoding="utf-8").startswith('{"schema_version"')
    _cli(tmp_path, environment, "backup", "--archive", f"{writer}-after.zip")


@pytest.mark.parametrize("with_object", [False, True], ids=["empty", "with-object"])
def test_audio_documentation_objects_never_block_backup_restore_or_inventory(tmp_path, monkeypatch, with_object):
    import hashlib
    from types import SimpleNamespace
    from config.settings import settings
    from src.model_fabric import audio_documentation as documentation
    from src.workspace.state_registry import production_workspace_inventory
    root = _workspace(tmp_path)
    monkeypatch.setattr(settings, "workspace_dir", str(root))
    environment = {**os.environ, **_env(root), "PYTHONPATH": str(ROOT / "backend")}
    os.close(documentation.object_directory())  # <workspace>/.model-fabric/audio-documentation/objects
    raw = b"bounded official documentation bytes"
    source = SimpleNamespace(object_id="a" * 32 + ".source", size_bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    if with_object:
        documentation.private_write(source.object_id, raw)
        assert documentation.private_read(source) == raw

    inventory = production_workspace_inventory(root)
    assert inventory["status"] != "blocked", inventory
    entries = {entry["logical_path"]: entry for entry in canonical_workspace_registry(root).build_manifest()["entries"]}
    assert entries[".model-fabric"]["state_class"] == "cache"
    archive = _cli(tmp_path, environment, "backup", "--archive", "audio-docs.zip")
    import zipfile
    with zipfile.ZipFile(archive["archive_path"]) as bundle:
        # Rebuildable objects are never archived.
        assert not any(".model-fabric" in name and name.endswith(".source") for name in bundle.namelist())
    _cli(tmp_path, environment, "restore", "--archive", archive["archive_path"], "--confirm")
    assert production_workspace_inventory(root)["status"] != "blocked"
    _cli(tmp_path, environment, "backup", "--archive", "after-restore.zip")
    # The canonical attestation row survives in seraph.db while its object is
    # rebuildable: a missing object fails closed with a typed reason.
    object_path = root / ".model-fabric" / "audio-documentation" / "objects" / source.object_id
    object_path.unlink(missing_ok=True)
    with pytest.raises(documentation.DocumentationError) as missing:
        documentation.private_read(source)
    assert missing.value.code == "audio_documentation_source_missing"
