from __future__ import annotations

from contextlib import closing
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


FIRST_USE_PATHS = ("plans", "reports", "notes", "extensions-state.json", "starter-packs.json",
                   "model-fabric-settings.json", "screen-analysis-settings.json")


def _lifecycle_cli(root: Path, *arguments: str) -> subprocess.CompletedProcess:
    environment = {**os.environ, **_env(root), "PYTHONPATH": str(ROOT / "backend")}
    return subprocess.run([sys.executable, str(CLI), "--base-dir", str(root.parent), *arguments],
                          env=environment, cwd=ROOT, capture_output=True, text=True, check=False)


def test_a_new_install_can_back_up_restore_and_roll_back_before_first_use_files_exist(tmp_path):
    """#1138: a started install has none of these until first use; its backup was refused."""
    root = _workspace(tmp_path)
    for name in FIRST_USE_PATHS:
        path = root / name
        path.rmdir() if path.is_dir() else path.unlink()
    backup = _lifecycle_cli(root, "backup", "--archive", "new.zip")
    assert backup.returncode == 0, backup.stdout
    # Used since: the restore returns the state of the backup, the rollback the later one.
    (root / "notes").mkdir()
    (root / "notes" / "later.md").write_text("later\n", encoding="utf-8")
    (root / "soul.md").write_text("changed\n", encoding="utf-8")
    restore = _lifecycle_cli(root, "restore", "--archive", "new.zip", "--confirm")
    assert restore.returncode == 0, restore.stdout
    assert (root / "soul.md").read_text(encoding="utf-8") == "canonical\n" and not (root / "notes").exists()
    rollback = _lifecycle_cli(root, "rollback", "--restore-id", json.loads(restore.stdout)["restore_id"], "--confirm")
    assert rollback.returncode == 0, rollback.stdout
    assert (root / "notes" / "later.md").read_text(encoding="utf-8") == "later\n"
    assert (root / "soul.md").read_text(encoding="utf-8") == "changed\n"


_KILLED_WRITER = """
import os, sqlite3, sys
database = sqlite3.connect(sys.argv[1])
database.execute("PRAGMA journal_mode=WAL")
database.execute("PRAGMA wal_autocheckpoint=0")
database.execute("UPDATE records SET value = 'written-before-the-kill'")
database.commit()
os._exit(9)
"""


def _stored_value(root: Path) -> str:
    with closing(sqlite3.connect(root / "seraph.db")) as database:
        return database.execute("SELECT value FROM records").fetchone()[0]


def test_a_backup_after_a_killed_backend_holds_its_last_writes(tmp_path):
    """#1138: they are only in the write-ahead log, which no archive contains."""
    root = _workspace(tmp_path)
    assert subprocess.run([sys.executable, "-c", _KILLED_WRITER, str(root / "seraph.db")], check=False).returncode == 9
    assert (root / "seraph.db-wal").stat().st_size > 0
    # The second backup meets the sidecars the first one's read left behind.
    for name in ("killed.zip", "again.zip"):
        created = _lifecycle_cli(root, "backup", "--archive", name)
        assert created.returncode == 0, created.stdout
    for name in ("killed.zip", "again.zip"):
        with closing(sqlite3.connect(root / "seraph.db")) as database:
            database.execute("UPDATE records SET value = 'later'")
            database.commit()
        restored = _lifecycle_cli(root, "restore", "--archive", name, "--confirm")
        assert restored.returncode == 0, restored.stdout
        assert _stored_value(root) == "written-before-the-kill"


@pytest.mark.parametrize("writing", [False, True])
def test_a_backup_beside_another_database_connection(tmp_path, writing):
    """An idle one leaves an empty log, which restores; an open transaction refuses the backup."""
    root = _workspace(tmp_path)
    with closing(sqlite3.connect(root / "seraph.db", isolation_level=None, timeout=0)) as other:
        other.execute("PRAGMA journal_mode=WAL")
        other.execute("UPDATE records SET value = 'committed'")
        if writing:
            other.execute("BEGIN IMMEDIATE")
            other.execute("UPDATE records SET value = 'uncommitted'")
        created = _lifecycle_cli(root, "backup", "--archive", "beside.zip")
        if writing:
            other.execute("ROLLBACK")
    if writing:
        assert created.returncode == 78 and "database open" in json.loads(created.stdout)["detail"]
        assert not (workspace_backup_dir_for(root) / "beside.zip").exists()
        return
    assert created.returncode == 0, created.stdout
    restored = _lifecycle_cli(root, "restore", "--archive", "beside.zip", "--confirm")
    assert restored.returncode == 0, restored.stdout
    assert _stored_value(root) == "committed"


def test_model_settings_are_required_once_inference_was_set_up(tmp_path):
    """A backup without them could not be restored, so it is refused; a new install's is not."""
    from src.workspace.production import write_lifecycle_receipt

    root = _workspace(tmp_path)
    (root / "model-fabric-settings.json").unlink()
    created = _lifecycle_cli(root, "backup", "--archive", "before.zip")
    assert created.returncode == 0, created.stdout
    assert "model-fabric-settings.json" in json.loads(created.stdout)["absent_optional_paths"]
    workspace = resolve_production_workspace(_env(root), base_dir=tmp_path)
    receipt = read_lifecycle_receipt(workspace) or {}
    write_lifecycle_receipt(workspace, {**receipt, "provider_policy": {"revision": 1}})
    refused = _lifecycle_cli(root, "backup", "--archive", "after.zip")
    assert refused.returncode == 78 and "Nothing was archived" in json.loads(refused.stdout)["detail"], refused.stdout


def _insert(database: sqlite3.Connection, table: str, **given) -> dict:
    """A row of the real schema: the given values, and a filler for what else is required."""
    row = {}
    for _, name, kind, required, _, _ in database.execute(f"PRAGMA table_info({table})"):
        filler = (0 if "INT" in kind or "BOOL" in kind else "2026-12-01T00:00:00" if "DATE" in kind
                  else "{}" if name.endswith("_json") else f"{name}-x")
        row[name] = given.get(name, filler if required else None)
    database.execute(f"INSERT OR REPLACE INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                     tuple(row.values()))
    return row


def _real_schema(root: Path) -> None:
    import sqlalchemy
    import sqlmodel
    import src.db.models  # noqa: F401 - registers the tables

    engine = sqlalchemy.create_engine(f"sqlite:///{root / 'seraph.db'}")
    sqlmodel.SQLModel.metadata.create_all(engine)
    engine.dispose()


def _record_inference(root: Path, operations: int) -> None:
    """The ledger after that many settled requests, sealed and witnessed like the runtime does."""
    from src.workspace import accounting_witness as codec
    from src.workspace.production import write_lifecycle_receipt

    with closing(sqlite3.connect(root / "seraph.db")) as database:
        database.row_factory = sqlite3.Row
        for index in range(operations):
            if database.execute("SELECT 1 FROM workflow_run_states WHERE id = ?", (f"j{index}",)).fetchone():
                continue
            _insert(database, "workflow_run_states", id=f"j{index}", run_identity=f"job-{index}", run_fingerprint=f"f{index}",
                    revision=1, fencing_token=1, status="succeeded")
            row = _insert(database, "inference_cost_reservations", operation_id=f"op-{index}", deployment_id="deployment",
                          job_id=f"job-{index}", owner_id="owner", period_id="2026-12", state="settled", sequence=index,
                          actual_cost_microusd=5, bound_microusd=9, evidence_json="[]", revision=1)
            database.execute("UPDATE inference_cost_reservations SET ledger_row_digest = ? WHERE operation_id = ?",
                             (codec.row_digest(row), row["operation_id"]))
        rows = [dict(row) for row in database.execute("SELECT * FROM inference_cost_reservations")]
        sealed = dict(id="account", deployment_id="deployment", revision=operations, settings_history_json="[]",
                      ledger_digest="v2:", ledger_totals_json=json.dumps(codec.ledger_totals(rows)))
        account = _insert(database, "inference_accounting_owners", **sealed)
        account = _insert(database, "inference_accounting_owners",
                          **{**sealed, "ledger_digest": codec.ledger_digest(account, rows)})
        database.commit()
    workspace = ProductionWorkspace(host_root=root, lifecycle_path=root.parent / "docker-data/prod/workspace-lifecycle")
    write_lifecycle_receipt(workspace, {**read_lifecycle_receipt(workspace), "inference_accounting": codec.witness(account)})


_OLDER_LEDGERS = {
    "current": (),
    "before-v2": ("DROP INDEX ix_inference_cost_reservations_row_digest",
                  "ALTER TABLE inference_cost_reservations DROP COLUMN ledger_row_digest",
                  "ALTER TABLE inference_accounting_owners DROP COLUMN ledger_totals_json"),
    "none": ("DROP TABLE inference_cost_reservations", "DROP TABLE inference_accounting_owners"),
}


@pytest.mark.parametrize("archived", list(_OLDER_LEDGERS))
def test_a_backup_restores_and_rolls_back_after_more_inference(tmp_path, archived):
    """#1138: the restore keeps the newer ledger, and that difference refused it."""
    root = _workspace(tmp_path)
    _real_schema(root)
    assert _lifecycle_cli(root, "identity").returncode == 0
    _record_inference(root, 1)
    current = (root / "seraph.db").read_bytes()
    with closing(sqlite3.connect(root / "seraph.db")) as database:
        for statement in _OLDER_LEDGERS[archived]:
            database.execute(statement)
        database.commit()
    created = _lifecycle_cli(root, "backup", "--archive", "used.zip")
    assert created.returncode == 0, created.stdout
    (root / "seraph.db").write_bytes(current)
    _record_inference(root, 3)
    with closing(sqlite3.connect(root / "seraph.db")) as database:
        database.execute("UPDATE records SET value = 'later'")
        database.commit()

    def operations() -> list[tuple]:
        with closing(sqlite3.connect(root / "seraph.db")) as database:
            return database.execute("SELECT operation_id, job_id FROM inference_cost_reservations "
                                    "JOIN workflow_run_states ON run_identity = job_id ORDER BY 1").fetchall()

    restored = _lifecycle_cli(root, "restore", "--archive", "used.zip", "--confirm")
    assert restored.returncode == 0, restored.stdout
    assert _stored_value(root) == "database-value"
    assert operations() == [(f"op-{index}", f"job-{index}") for index in range(3)]
    _record_inference(root, 4)
    rolled_back = _lifecycle_cli(root, "rollback", "--restore-id", json.loads(restored.stdout)["restore_id"], "--confirm")
    assert rolled_back.returncode == 0, rolled_back.stdout
    assert _stored_value(root) == "later" and len(operations()) == 4
    assert _lifecycle_cli(root, "backup").returncode == 0


@pytest.mark.parametrize(("statement", "message"), [
    ("INSERT INTO records VALUES ('r2', 'added')", "row_count mismatch: records"),
    ("DELETE FROM records", "row_count mismatch: records"),
    ("DELETE FROM workflow_run_states", "row_count mismatch: workflow_run_states"),
    ("DELETE FROM inference_cost_reservations", "row_count mismatch: inference_cost_reservations"),
    ("ALTER TABLE records ADD COLUMN extra TEXT", "schema_fingerprint mismatch: records"),
    ("ALTER TABLE workflow_run_states ADD COLUMN extra TEXT", "schema_fingerprint mismatch: workflow_run_states"),
    ("CREATE TABLE other (id TEXT)", "table_count mismatch"),
    ("DROP TABLE records", "table_count mismatch"),
    ("CREATE VIEW other AS SELECT 1", "schema_object_count mismatch"),
])
def test_reconciliation_may_change_nothing_but_the_ledger_and_its_jobs(tmp_path, statement, message):
    from src.workspace import reconcile_production_restore, restore_workspace

    root = _workspace(tmp_path)
    _real_schema(root)
    assert _lifecycle_cli(root, "identity").returncode == 0
    _record_inference(root, 1)
    created = _lifecycle_cli(root, "backup", "--archive", "used.zip")
    assert created.returncode == 0, created.stdout

    def reconcile(*, stage, **arguments):
        receipt = reconcile_production_restore(stage=stage, **arguments)
        with closing(sqlite3.connect(stage / "seraph.db")) as database:
            database.execute(statement)
            database.commit()
        return receipt

    workspace = resolve_production_workspace(_env(root), base_dir=tmp_path)
    with pytest.MonkeyPatch.context() as patch:
        for name, value in {**_env(root), "SERAPH_WORKSPACE_LIFECYCLE_PATH": str(workspace.lifecycle_directory)}.items():
            patch.setenv(name, value)
        with maintenance_fence(workspace), pytest.raises(WorkspaceLifecycleError, match=message):
            restore_workspace(root, Path(json.loads(created.stdout)["archive_path"]), confirm=True,
                              registry=canonical_workspace_registry(root), reconcile_restore=reconcile)
    assert _stored_value(root) == "database-value"


def test_more_rows_than_archive_members_do_not_block_a_restore(tmp_path):
    """#1138: sessions and authority rows were counted against the limit for files in an archive."""
    from src.workspace.lifecycle import MAX_ARCHIVE_MEMBERS

    root = _workspace(tmp_path)
    with closing(sqlite3.connect(root / "seraph.db")) as database:
        database.execute("CREATE TABLE operator_sessions (id TEXT PRIMARY KEY, revoked_at TEXT)")
        database.executemany("INSERT INTO operator_sessions VALUES (?, NULL)",
                             ((str(index),) for index in range(MAX_ARCHIVE_MEMBERS + 1)))
        database.commit()
    created = _lifecycle_cli(root, "backup", "--archive", "many.zip")
    assert created.returncode == 0, created.stdout
    restored = _lifecycle_cli(root, "restore", "--archive", "many.zip", "--confirm")
    assert restored.returncode == 0, restored.stdout
    assert _lifecycle_cli(root, "status").returncode == 0


def test_settings_that_were_only_revoked_restore_again(tmp_path, monkeypatch, capsys):
    """An abandoned restore can leave revoked settings without any provider setup."""
    cli, arguments = _prepared(tmp_path, monkeypatch, capsys, "restore")
    settings = cli.root / "model-fabric-settings.json"
    settings.unlink()
    cut = 1
    while not settings.exists():
        assert cli.run(*arguments, cut_after=cut) is None
        assert cli.run("identity")["exit"] == 0
        cut += 1
    revoked = json.loads(settings.read_text())
    assert revoked["egress_revoked"] is True and "near_tee" not in revoked
    assert cli.run("backup", "--archive", "revoked.zip")["exit"] == 0
    restored = cli.run("restore", "--archive", "revoked.zip", "--confirm")
    assert restored["exit"] == 0, restored
    assert json.loads(settings.read_text())["egress_revoked"] is True


def test_lock_files_and_files_left_by_a_crashed_write_block_neither_a_backup_nor_the_next_write(tmp_path, monkeypatch):
    from config.settings import settings
    from src.browser.task_lane import BrowserTaskLane
    from src.extensions.state import load_extension_state_payload, save_extension_state_payload
    from src.workflows.repair_capacity import RepoRepairCapacityLane

    root = _workspace(tmp_path)
    monkeypatch.setattr(settings, "workspace_dir", str(root))
    for name in ("extensions-state.json", ".seraph-workspace-maintenance.lock"):
        for pid in (4242, os.getpid()):
            (root / f".{name}.{pid}.tmp").write_text("torn", encoding="utf-8")
    save_extension_state_payload({"extensions": {"example": {"enabled": True}}})
    # The lock files the first browser task and repository repair leave behind.
    BrowserTaskLane(root).acquire().release()
    RepoRepairCapacityLane(root).acquire().release()
    assert {"extensions-state.json.lock", ".browser-task-lane.lock", ".repo-repair-execution.lock"} <= set(os.listdir(root))
    assert load_extension_state_payload()["extensions"] == {"example": {"enabled": True}}
    assert not (root / f".extensions-state.json.{os.getpid()}.tmp").exists()
    created = _lifecycle_cli(root, "backup", "--archive", "left.zip")
    assert created.returncode == 0, created.stdout
    restored = _lifecycle_cli(root, "restore", "--archive", "left.zip", "--confirm")
    assert restored.returncode == 0, restored.stdout
    assert not list(root.glob(".*.tmp"))


@pytest.mark.parametrize(("path", "required", "accepted"), [
    ("notes", True, True), ("starter-packs.json", True, True),  # as every archive made before #1138 records them
    ("soul.md", False, False), (".vault-key", False, False)])
def test_archives_made_before_first_use_paths_were_optional_still_restore(tmp_path, path, required, accepted):
    from tests.test_workspace_lifecycle import _rewrite_archive_manifest

    root = _workspace(tmp_path)
    (root / "notes" / "kept.md").write_text("kept\n", encoding="utf-8")
    created = _lifecycle_cli(root, "backup", "--archive", "current.zip")
    assert created.returncode == 0, created.stdout
    archive = Path(json.loads(created.stdout)["archive_path"])

    def record(manifest):
        for entries in (manifest["workspace_manifest"]["entries"], manifest["archive_entries"]):
            for entry in entries:
                if entry["logical_path"] == path or entry["logical_path"].startswith(path + "/"):
                    entry["required"] = required

    _rewrite_archive_manifest(archive, archive.with_name("older.zip"), record)
    (root / "notes" / "kept.md").write_text("changed\n", encoding="utf-8")
    restore = _lifecycle_cli(root, "restore", "--archive", "older.zip", "--confirm")
    assert (restore.returncode == 0) is accepted, restore.stdout
    assert (root / "notes" / "kept.md").read_text(encoding="utf-8") == ("kept\n" if accepted else "changed\n")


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


def _used_install(tmp_path: Path) -> Path:
    """A workspace with a real memory index, its state files and an extension rollback copy."""
    import lancedb

    root = _workspace(tmp_path)
    lancedb.connect(str(root / "lance")).create_table("memories__test", data=[{"id": "m1", "vector": [0.0, 1.0]}])
    for name in ("near-tee-embedding-index.json", ".near-tee-embedding-index.json.lock",
                 ".near-tee-embedding-index.json.active", ".near-tee-embedding-index.json.4242.tmp"):
        (root / name).write_text("{}", encoding="utf-8")
    copy = root / ".seraph-extension-snapshots" / "example" / "example-1"
    copy.mkdir(parents=True)
    (copy / "manifest.yaml").write_text("id: example\n", encoding="utf-8")
    return root


@pytest.mark.parametrize("older", [False, True])
def test_an_install_with_a_memory_index_restores_without_it_and_rolls_back_with_it(tmp_path, monkeypatch, older):
    """#1138: its backup or its restore was refused. The index is derived: recall is lexical until a re-index."""
    import lancedb

    root = _used_install(tmp_path)
    if older:
        # Archives from before this change also list the files below those directories.
        monkeypatch.setattr("src.workspace.state_registry.REBUILT_DIRECTORIES", ())
        workspace = resolve_production_workspace(_env(root), base_dir=tmp_path)
        with maintenance_fence(workspace):
            backup_workspace(root, registry=canonical_workspace_registry(root), archive_path=workspace.backup_root / "used.zip")
    else:
        created = _lifecycle_cli(root, "backup", "--archive", "used.zip")
        assert created.returncode == 0, created.stdout
    restored = _lifecycle_cli(root, "restore", "--archive", "used.zip", "--confirm")
    assert restored.returncode == 0, restored.stdout
    receipt = json.loads(restored.stdout)
    assert (receipt["stage_receipt"]["restore_reconciliation"]["derived_rebuild"]["stored_derived_files"] > 1) is older
    assert _stored_value(root) == "database-value"
    # Not even an empty table directory: that would look like a damaged index.
    assert list((root / "lance").iterdir()) == list((root / ".seraph-extension-snapshots").iterdir()) == []
    assert not list(root.glob("*near-tee-embedding-index*"))
    database = lancedb.connect(str(root / "lance"))
    assert database.create_table("memories__test", data=[{"id": "m2", "vector": [0.0, 1.0]}]).count_rows() == 1
    rolled_back = _lifecycle_cli(root, "rollback", "--restore-id", receipt["restore_id"], "--confirm")
    assert rolled_back.returncode == 0, rolled_back.stdout
    assert lancedb.connect(str(root / "lance")).open_table("memories__test").to_arrow()["id"].to_pylist() == ["m1"]
    assert (root / "near-tee-embedding-index.json").is_file()


# Ends like a power cut right after the Nth rename of a workspace directory (0: before the journal).
_CRASHING_CLI = """
import os, sys
sys.path.insert(0, sys.argv[1])
import workspace_cli
from src.workspace import lifecycle
remaining, replace = int(sys.argv[2]), lifecycle._replace_root
def crash(*args, **kwargs):
    global remaining
    replace(*args, **kwargs)
    remaining -= 1
    if remaining == 0:
        os._exit(9)
lifecycle._replace_root = crash
if remaining == 0:
    lifecycle._write_journal = lambda *args, **kwargs: os._exit(9)
raise SystemExit(workspace_cli.main(sys.argv[3:]))
"""


def _crash_cli(root: Path, renames: int, *arguments: str) -> None:
    result = subprocess.run([sys.executable, "-c", _CRASHING_CLI, str(ROOT / "backend"), str(renames),
                             "--base-dir", str(root.parent), *arguments],
                            env={**os.environ, **_env(root)}, cwd=ROOT, capture_output=True, text=True, check=False)
    assert result.returncode == 9, result


def test_restores_can_follow_each_other_and_keep_every_backup(tmp_path):
    """#1138: the third one was refused, and older archives were deleted."""
    root = _workspace(tmp_path)
    archives = []
    for number in range(5):
        (root / "soul.md").write_text(f"{number}\n", encoding="utf-8")
        archives.append(Path(json.loads(_lifecycle_cli(root, "backup").stdout)["archive_path"]))
    restored = []
    for number, archive in enumerate(archives):
        result = _lifecycle_cli(root, "restore", "--archive", str(archive), "--confirm")
        assert result.returncode == 0, result.stdout
        restored.append(json.loads(result.stdout)["restore_id"])
        assert (root / "soul.md").read_text() == f"{number}\n"
        assert json.loads(_lifecycle_cli(root, "recover", "--confirm").stdout)["status"] == "clean"
    assert all(archive.is_file() for archive in archives)
    for number, restore_id in ((3, restored[4]), (2, restored[3])):
        result = _lifecycle_cli(root, "rollback", "--restore-id", restore_id, "--confirm")
        assert result.returncode == 0, result.stdout
        assert (root / "soul.md").read_text() == f"{number}\n"


@pytest.mark.parametrize("command", ["restore", "recover"])
def test_a_restore_killed_while_unpacking_blocks_nothing(tmp_path, command):
    root = _workspace(tmp_path)
    assert _lifecycle_cli(root, "backup", "--archive", "a.zip").returncode == 0
    (root / "soul.md").write_text("later\n", encoding="utf-8")
    arguments = ["restore", "--archive", "a.zip", "--confirm"]
    _crash_cli(root, 0, *arguments)
    staging = root.with_name(root.name + ".restore-staging")
    assert any(stage.is_dir() and any(stage.iterdir()) for stage in staging.iterdir())
    assert _lifecycle_cli(root, "identity").returncode == 0  # nothing was moved: Seraph still starts
    result = _lifecycle_cli(root, *(arguments if command == "restore" else ["recover", "--confirm"]))
    assert result.returncode == 0, result.stdout
    assert (root / "soul.md").read_text() == ("canonical\n" if command == "restore" else "later\n")
    assert not any(staging.iterdir())


@pytest.mark.parametrize("earlier", [0, 1, 2])
@pytest.mark.parametrize("operation", ["restore", "rollback"])
@pytest.mark.parametrize("renames", [1, 2])
def test_recover_finishes_an_interrupted_restore_or_rollback(tmp_path, operation, renames, earlier):
    """#1138: nothing starts, archives or replaces a half-moved workspace before ``recover``."""
    root = _workspace(tmp_path)
    assert _lifecycle_cli(root, "backup", "--archive", "a.zip").returncode == 0
    arguments = ["restore", "--archive", "a.zip", "--confirm"]
    for _ in range(earlier):
        assert _lifecycle_cli(root, *arguments).returncode == 0
    (root / "soul.md").write_text("later\n", encoding="utf-8")
    if operation == "rollback":
        restored = _lifecycle_cli(root, *arguments)
        assert restored.returncode == 0, restored.stdout
        arguments = ["rollback", "--restore-id", json.loads(restored.stdout)["restore_id"], "--confirm"]
    _crash_cli(root, renames, *arguments)
    assert root.exists() is (renames == 2)
    if renames == 1:
        # The operator may try an empty directory in its place: it is never adopted or overwritten.
        root.mkdir(mode=0o700)
        refused = _lifecycle_cli(root, "recover", "--confirm")
        assert refused.returncode == 78 and "No generation was deleted" in json.loads(refused.stdout)["detail"]
        assert _lifecycle_cli(root, "identity").returncode == 78
        for left in root.iterdir():
            left.unlink()
        root.rmdir()
    for command in (["identity"], ["backup"], arguments):
        refused = _lifecycle_cli(root, *command)
        assert refused.returncode == 78 and "recover --confirm" in json.loads(refused.stdout)["detail"], refused.stdout
    assert _lifecycle_cli(root, "recover").returncode == 78
    recovered = _lifecycle_cli(root, "recover", "--confirm")
    assert recovered.returncode == 0 and json.loads(recovered.stdout)["status"] == "recovered", recovered.stdout
    assert (root / "soul.md").read_text() == ("canonical\n" if operation == "restore" else "later\n")
    assert json.loads(_lifecycle_cli(root, "status").stdout)["status"] == "ready"
    assert _lifecycle_cli(root, "identity").returncode == 0
    again = _lifecycle_cli(root, "recover", "--confirm")
    assert again.returncode == 0 and json.loads(again.stdout)["status"] == "clean", again.stdout


class _PowerCut(BaseException):
    """Ends an operation where no handler of the code under test can react."""


class _SteppedCli:
    """The CLI in this process, cut off after the Nth durable step of one command."""

    def __init__(self, tmp_path: Path, monkeypatch, capsys) -> None:
        import workspace_cli
        from src.workspace import accounting_witness, lifecycle, production

        self.root, self.main, self.capsys, self.remaining = _workspace(tmp_path), workspace_cli.main, capsys, 0
        for name, value in {**_env(self.root), "SERAPH_WORKSPACE_LIFECYCLE_PATH": str(tmp_path / "lifecycle")}.items():
            monkeypatch.setenv(name, value)
        for module, name in ((lifecycle, "_replace_root"), (lifecycle, "_write_journal"), (lifecycle, "_remove_tree"),
                             (accounting_witness, "_write_configuration_file"), (production, "_write_private_checkpoint"),
                             (production, "_write_lifecycle_receipt_locked")):
            monkeypatch.setattr(module, name, self._step(getattr(module, name)))

    def _step(self, function):
        def stepped(*args, **kwargs):
            result = function(*args, **kwargs)
            self.remaining -= 1
            if self.remaining == 0:
                raise _PowerCut
            return result
        return stepped

    def run(self, *arguments: str, cut_after: int = 0) -> dict | None:
        """The receipt, or None when the power cut came first."""
        self.remaining = cut_after
        self.capsys.readouterr()
        try:
            code = self.main(["--base-dir", str(self.root.parent), *arguments])
        except _PowerCut:
            return None
        finally:
            self.remaining = 0
        return {"exit": code, **json.loads(self.capsys.readouterr().out)}

    def save(self, marker: str, *, configured: bool = True) -> None:
        from src.workspace.accounting_witness import publish_policy_configuration

        (self.root / "soul.md").write_text(marker, encoding="utf-8")
        if configured:
            current = json.loads((self.root / "model-fabric-settings.json").read_text())
            publish_policy_configuration(self.root, {
                "near_tee": {"api_base": "https://cloud-api.near.ai/v1"}, "marker": marker,
                "egress_revision": current.get("egress_revision", 0) + 1})


def _prepared(tmp_path: Path, monkeypatch, capsys, operation: str) -> tuple[_SteppedCli, list[str]]:
    cli = _SteppedCli(tmp_path, monkeypatch, capsys)
    assert cli.run("identity")["exit"] == 0
    cli.save("archived")
    assert cli.run("backup", "--archive", "a.zip")["exit"] == 0
    cli.save("later")
    arguments = ["restore", "--archive", "a.zip", "--confirm"]
    if operation == "rollback":
        arguments = ["rollback", "--restore-id", cli.run(*arguments)["restore_id"], "--confirm"]
    return cli, arguments


@pytest.mark.parametrize("operation", ["restore", "rollback"])
def test_every_interruption_also_of_recover_leaves_one_whole_generation(tmp_path, monkeypatch, capsys, operation):
    """#1138: after each durable step of the operation and then of ``recover``, with model settings in use."""
    from src.workspace.accounting_witness import policy_continuity

    seen, cut, finished = set(), 0, False
    while not finished:
        cut, again, recovered = cut + 1, 0, False
        while not recovered:
            again += 1
            case = tmp_path / f"{cut}-{again}"
            case.mkdir()
            with monkeypatch.context() as patch:
                cli, arguments = _prepared(case, patch, capsys, operation)
                result = cli.run(*arguments, cut_after=cut)
                if result is not None:
                    assert result["exit"] == 0, result
                    finished = True
                    break
                receipt = cli.run("recover", "--confirm", cut_after=again)
                recovered = receipt is not None
                if not recovered:
                    receipt = cli.run("recover", "--confirm")
                where = f"cut after step {cut}, recover cut after step {again}: {receipt}"
                assert receipt["exit"] == 0, where
                assert cli.run("identity")["exit"] == 0, where
                settings = json.loads((cli.root / "model-fabric-settings.json").read_text())
                generation = (cli.root / "soul.md").read_text()
                assert settings["marker"] == generation, where
                assert policy_continuity(ProductionWorkspace(host_root=cli.root), settings)[0], where
                seen.add(generation)
                assert cli.run("backup")["exit"] == 0, where
                assert cli.run("restore", "--archive", "a.zip", "--confirm")["exit"] == 0, where
    assert seen == {"archived", "later"} and cut > 5


def test_an_abandoned_restore_keeps_the_settings_and_asks_for_consent_again(tmp_path, monkeypatch, capsys):
    """Without ``recover``: the next start settles it, also where inference was never set up."""
    from src.workspace.accounting_witness import publish_policy_configuration

    cli, arguments = _prepared(tmp_path, monkeypatch, capsys, "restore")
    settings = cli.root / "model-fabric-settings.json"
    active = json.loads(settings.read_text())
    cut = 1
    while cli.run(*arguments, cut_after=cut) is None and not list(cli.root.parent.glob("*.backups/*/restore-journal.json")):
        cut += 1
        assert cli.run("identity")["exit"] == 0
        current = json.loads(settings.read_text())
        assert current["marker"] == "later" and current["near_tee"] == active["near_tee"]
    assert current["egress_revoked"] is True and current["egress_revision"] > active["egress_revision"]
    assert cli.run("recover", "--confirm")["exit"] == 0
    assert cli.run("accounting-reconcile", "--policy", "--confirm")["status"] == "already_reconciled"
    current = json.loads(settings.read_text())
    assert current["marker"] == "later"
    # Consent can be given again on top of it.
    publish_policy_configuration(cli.root, {**current, "egress_revoked": False, "egress_revision": current["egress_revision"] + 1},
                                 expected_revision=current["egress_revision"])


def test_a_new_device_number_after_a_reboot_does_not_stop_recovery(tmp_path, monkeypatch, capsys):
    cli, arguments = _prepared(tmp_path, monkeypatch, capsys, "restore")
    assert cli.run(*arguments)["exit"] == 0
    for journal in cli.root.parent.glob("*.backups/*/restore-journal.json"):
        from src.workspace import lifecycle

        record = json.loads(journal.read_text())
        for name in ("workspace_root_identity", "stage_root_identity", "promoted_root_identity"):
            record[name]["device"] += 1
        lifecycle._write_journal(journal, record)
    assert cli.run("recover", "--confirm")["status"] == "clean"
    assert cli.run(*arguments)["exit"] == 0


def test_retention_keeps_generations_that_can_be_rolled_back_and_survives_a_cut(tmp_path, monkeypatch, capsys):
    cli, arguments = _prepared(tmp_path, monkeypatch, capsys, "restore")
    first = cli.run(*arguments)["restore_id"]
    for _ in range(4):
        restored = cli.run(*arguments)
        assert cli.run("rollback", "--restore-id", restored["restore_id"], "--confirm")["exit"] == 0
    assert cli.run("rollback", "--restore-id", first, "--confirm")["exit"] == 0
    assert (cli.root / "soul.md").read_text() == "later"
    # A removal cut off half-way leaves a name that is no record.
    half = cli.root.with_name(cli.root.name + ".backups") / ".removing-restore-half-removed-01"
    (half / "previous-workspace").mkdir(parents=True)
    assert cli.run("recover", "--confirm")["status"] == "clean"
    assert cli.run(*arguments)["exit"] == 0 and not half.exists()


def test_backup_holds_the_composition_patch_and_names_a_foreign_file(tmp_path):
    root = _workspace(tmp_path)
    patch = root / "composition.patch.json"
    patch.write_text("[]\n", encoding="utf-8")
    patch.chmod(0o600)
    assert _lifecycle_cli(root, "backup", "--archive", "a.zip").returncode == 0
    patch.unlink()
    assert _lifecycle_cli(root, "restore", "--archive", "a.zip", "--confirm").returncode == 0
    assert patch.read_text() == "[]\n" and patch.stat().st_mode & 0o777 == 0o600
    for name in ("hello.txt", "report (1), final.md"):
        (root / name).write_text("x", encoding="utf-8")
        refused = _lifecycle_cli(root, "backup")
        assert refused.returncode == 78 and f"'{name}'" in json.loads(refused.stdout)["detail"]
        (root / name).unlink()


def test_a_configured_vault_key_needs_no_key_file(tmp_path, monkeypatch):
    """#1138: such an install never has the file, so every backup was refused, without a reason."""
    root = _workspace(tmp_path)
    key = (root / ".vault-key").read_bytes()
    assert _lifecycle_cli(root, "backup", "--archive", "with-file.zip").returncode == 0
    (root / ".vault-key").unlink()
    for command in (("backup",), ("restore", "--archive", "with-file.zip", "--confirm")):
        refused = _lifecycle_cli(root, *command)
        assert refused.returncode == 78 and "no vault key" in json.loads(refused.stdout)["detail"], refused.stdout
    with monkeypatch.context() as patch:
        patch.setenv("VAULT_ENCRYPTION_KEY", "configured")
        assert _lifecycle_cli(root, "backup", "--archive", "configured.zip").returncode == 0
        for archive in ("with-file.zip", "configured.zip"):
            restored = _lifecycle_cli(root, "restore", "--archive", archive, "--confirm")
            assert restored.returncode == 0, restored.stdout
            assert not (root / ".vault-key").exists()
        # A key file made since the backup stays.
        (root / ".vault-key").write_bytes(key)
        assert _lifecycle_cli(root, "restore", "--archive", "configured.zip", "--confirm").returncode == 0
        assert (root / ".vault-key").read_bytes() == key
    refused = _lifecycle_cli(root, "restore", "--archive", "configured.zip", "--confirm")
    assert refused.returncode == 78 and "no vault key" in json.loads(refused.stdout)["detail"], refused.stdout


def test_a_backup_names_missing_state(tmp_path):
    root = _workspace(tmp_path)
    (root / "soul.md").unlink()
    (root / "mcp-servers.json").unlink()
    refused = _lifecycle_cli(root, "backup")
    assert refused.returncode == 78 and "mcp-servers.json, soul.md" in json.loads(refused.stdout)["detail"]


def test_scratch_and_cached_files_never_stop_a_backup(tmp_path):
    root = _workspace(tmp_path)
    for name in ("tmp", "cache", ".model-fabric"):
        (root / name / "env" / "a:b").mkdir(parents=True)
        (root / name / "env" / "python").symlink_to(sys.executable)
    created = _lifecycle_cli(root, "backup", "--archive", "a.zip")
    assert created.returncode == 0, created.stdout
    restored = _lifecycle_cli(root, "restore", "--archive", "a.zip", "--confirm")
    assert restored.returncode == 0, restored.stdout
    assert not list((root / "tmp").iterdir()) and not list((root / "cache").iterdir())


@pytest.mark.parametrize("settings", ["{", "[]", '{"near_tee": {"api_key": "x"}}', '{"egress_revision": "1"}'])
def test_model_settings_that_no_restore_accepts_refuse_the_backup(tmp_path, settings):
    root = _workspace(tmp_path)
    (root / "model-fabric-settings.json").write_text(settings, encoding="utf-8")
    refused = _lifecycle_cli(root, "backup")
    assert refused.returncode == 78 and "model-fabric-settings.json" in json.loads(refused.stdout)["detail"]


def test_model_settings_without_a_setup_restore_revoked(tmp_path, monkeypatch, capsys):
    cli, _arguments = _prepared(tmp_path, monkeypatch, capsys, "restore")
    settings = cli.root / "model-fabric-settings.json"
    settings.write_text('{"egress_revision": 1}', encoding="utf-8")
    assert cli.run("backup", "--archive", "empty.zip")["exit"] == 0
    restored = cli.run("restore", "--archive", "empty.zip", "--confirm")
    assert restored["exit"] == 0, restored
    current = json.loads(settings.read_text())
    assert current["egress_revoked"] is True and current["egress_revision"] > 2


def test_turned_off_skills_and_workflows_and_project_views_are_backed_up(tmp_path):
    """#1138: each of these features wrote a top-level path that refused every later backup."""
    from src.integrations.project_source import ProjectSourceService
    from src.skills.manager import SkillManager
    from src.workflows.manager import WorkflowManager

    root = _workspace(tmp_path)
    for manager, directory in ((SkillManager(), "skills"), (WorkflowManager(), "workflows")):
        manager.init(str(root / directory))
        manager._disabled.add("example")
        manager._save_config()
    view = root / ProjectSourceService.watch_view_path("owner/project")
    view.parent.mkdir(mode=0o700)
    view.write_text("view\n", encoding="utf-8")
    created = _lifecycle_cli(root, "backup", "--archive", "used.zip")
    assert created.returncode == 0, created.stdout
    for path in (root / "skills-config.json", root / "workflows-config.json", view):
        path.unlink()
    restored = _lifecycle_cli(root, "restore", "--archive", "used.zip", "--confirm")
    assert restored.returncode == 0, restored.stdout
    for name in ("skills-config.json", "workflows-config.json"):
        assert json.loads((root / name).read_text()) == {"disabled": ["example"]}
    assert view.read_text() == "view\n"


@pytest.mark.parametrize("names", [("Meeting 10:30.md",), ("back\\slash.md",), ("Todo.md", "todo.md")])
def test_a_backup_names_a_file_that_no_restore_would_accept(tmp_path, names):
    root = _workspace(tmp_path)
    for name in names:
        (root / "notes" / name).write_text(name, encoding="utf-8")
    if len(set(os.listdir(root / "notes"))) < len(names):
        pytest.skip("this disk does not tell the two names apart")
    refused = _lifecycle_cli(root, "backup", "--archive", "a.zip")
    assert refused.returncode == 78 and f"'notes/{names[-1]}' cannot be archived" in json.loads(refused.stdout)["detail"]
    assert not (workspace_backup_dir_for(root) / "a.zip").exists()


def test_an_archive_that_a_restore_would_refuse_is_never_published(tmp_path, monkeypatch):
    from src.workspace import lifecycle

    root = _workspace(tmp_path)
    workspace = resolve_production_workspace(_env(root), base_dir=tmp_path)
    monkeypatch.setattr(lifecycle, "MAX_ARCHIVE_MEMBERS", 1)
    with maintenance_fence(workspace), pytest.raises(WorkspaceLifecycleError, match="too many members"):
        backup_workspace(root, registry=canonical_workspace_registry(root), archive_path=workspace.backup_root / "a.zip")
    assert not list(workspace.backup_root.iterdir())


def test_the_longest_possible_file_name_restores(tmp_path):
    root = _workspace(tmp_path)
    longest = root / "notes" / ("n" * 255)
    longest.write_text("kept", encoding="utf-8")
    assert _lifecycle_cli(root, "backup", "--archive", "a.zip").returncode == 0
    longest.unlink()
    restored = _lifecycle_cli(root, "restore", "--archive", "a.zip", "--confirm")
    assert restored.returncode == 0, restored.stdout
    assert longest.read_text(encoding="utf-8") == "kept"


@pytest.mark.parametrize("damage", ["corrupt", "missing", "replaced", "older"])
def test_a_restore_without_the_installs_own_database_says_why_it_is_refused(tmp_path, damage):
    """The current spending record would be lost, so nothing is changed."""
    root = _workspace(tmp_path)
    _real_schema(root)
    assert _lifecycle_cli(root, "identity").returncode == 0
    _record_inference(root, 1)
    assert _lifecycle_cli(root, "backup", "--archive", "a.zip").returncode == 0
    database = root / "seraph.db"
    older = database.read_bytes()
    _record_inference(root, 2)
    database.unlink()
    if damage == "older":
        database.write_bytes(older)
    elif damage == "corrupt":
        database.write_bytes(b"not a database" * 400)
    elif damage == "replaced":
        _real_schema(root)
    identity = root.stat().st_ino
    refused = _lifecycle_cli(root, "restore", "--archive", "a.zip", "--confirm")
    assert refused.returncode == 78 and "own readable seraph.db" in json.loads(refused.stdout)["detail"], refused.stdout
    assert root.stat().st_ino == identity


@pytest.mark.parametrize("command", [("backup",), ("restore", "--archive", "a.zip", "--confirm")])
def test_a_locked_database_is_never_called_damaged(tmp_path, command):
    root = _workspace(tmp_path)
    assert _lifecycle_cli(root, "backup", "--archive", "a.zip").returncode == 0
    with closing(sqlite3.connect(root / "seraph.db", isolation_level=None)) as other:
        other.execute("BEGIN EXCLUSIVE")
        refused = _lifecycle_cli(root, *command)
        other.execute("ROLLBACK")
    detail = json.loads(refused.stdout)["detail"]
    assert refused.returncode == 78 and "nother program" in detail and "damaged" not in detail
    assert _lifecycle_cli(root, *command).returncode == 0


def test_a_backup_of_a_damaged_database_says_so(tmp_path):
    root = _workspace(tmp_path)
    (root / "seraph.db").write_bytes(b"not a database" * 400)
    refused = _lifecycle_cli(root, "backup")
    assert refused.returncode == 78 and "seraph.db is damaged" in json.loads(refused.stdout)["detail"], refused.stdout


def test_a_read_only_directory_restores_rolls_back_and_is_cleaned_up(tmp_path):
    root = _workspace(tmp_path)
    closed = root / "artifacts" / "closed"
    (closed / "inner").mkdir(parents=True)
    (closed / "inner" / "kept.md").write_text("kept\n", encoding="utf-8")
    for directory in (closed / "inner", closed):
        directory.chmod(0o555)
    created = _lifecycle_cli(root, "backup", "--archive", "a.zip")
    assert created.returncode == 0, created.stdout
    for _ in range(5):
        restored = _lifecycle_cli(root, "restore", "--archive", "a.zip", "--confirm")
        assert restored.returncode == 0, restored.stdout
        assert json.loads(restored.stdout)["cleanup"]["status"] in {"clean", "cleaned"}
    assert json.loads(restored.stdout)["cleanup"]["status"] == "cleaned"
    assert not list(workspace_backup_dir_for(root).glob(".removing-*"))
    rolled_back = _lifecycle_cli(root, "rollback", "--restore-id", json.loads(restored.stdout)["restore_id"], "--confirm")
    assert rolled_back.returncode == 0, rolled_back.stdout
    assert (closed / "inner" / "kept.md").read_text() == "kept\n"
    assert closed.stat().st_mode & 0o777 == (closed / "inner").stat().st_mode & 0o777 == 0o555


def test_a_failed_cleanup_does_not_hide_a_finished_restore(tmp_path, monkeypatch, capsys):
    from src.workspace import lifecycle

    cli, arguments = _prepared(tmp_path, monkeypatch, capsys, "restore")

    def failing(*_args, **_kwargs):
        raise WorkspaceLifecycleError("cannot remove old backup record")

    monkeypatch.setattr(lifecycle, "cleanup_workspace_backups", failing)
    restored = cli.run(*arguments)
    assert restored["exit"] == 0 and restored["cleanup"]["status"] == "failed"
    assert cli.run("rollback", "--restore-id", restored["restore_id"], "--confirm")["exit"] == 0


def test_a_workspace_copied_from_another_disk_is_told_how_to_restore_again(tmp_path):
    import shutil

    root = _workspace(tmp_path)
    assert _lifecycle_cli(root, "backup", "--archive", "a.zip").returncode == 0
    assert _lifecycle_cli(root, "restore", "--archive", "a.zip", "--confirm").returncode == 0
    original = root.with_name("original")
    root.rename(original)
    shutil.copytree(original, root)
    refused = _lifecycle_cli(root, "restore", "--archive", "a.zip", "--confirm")
    assert refused.returncode == 78 and "copied here" in json.loads(refused.stdout)["detail"], refused.stdout
    for record in workspace_backup_dir_for(root).glob("restore-*"):
        record.rename(tmp_path / record.name)
    restored = _lifecycle_cli(root, "restore", "--archive", "a.zip", "--confirm")
    assert restored.returncode == 0, restored.stdout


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
