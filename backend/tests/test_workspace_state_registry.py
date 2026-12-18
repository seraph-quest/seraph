import json
import sqlite3
from pathlib import Path

import pytest

from config.settings import settings
from src.artifacts.registry import build_artifact_record
from src.workspace import (
    AgentWorkspaceAccess,
    AmbiguousWorkspaceRootsError,
    ExternalReferencePolicy,
    ExternalReferenceSpec,
    UnknownWorkspacePathError,
    UnsupportedWorkspaceEntryError,
    WorkspaceConfig,
    WorkspaceDatabaseObjectSpec,
    WorkspaceIdentity,
    WorkspaceInventoryLimitError,
    WorkspacePathSpec,
    WorkspaceRootKind,
    WorkspaceStateClass,
    WorkspaceStateError,
    WorkspaceStateRegistry,
    canonical_agent_workspace_access,
    canonical_workspace_database_path,
    canonical_workspace_registry,
    production_workspace_inventory,
)


def _config(root: Path, *, expected_objects=None) -> WorkspaceConfig:
    return WorkspaceConfig(
        identity=WorkspaceIdentity("synthetic-test", root),
        declared_paths=(
            WorkspacePathSpec("seraph.db", WorkspaceStateClass.CANONICAL),
            WorkspacePathSpec("soul.md", WorkspaceStateClass.CANONICAL),
            WorkspacePathSpec("extensions", WorkspaceStateClass.CANONICAL),
            WorkspacePathSpec(".vault-key", WorkspaceStateClass.SECRET_RECOVERY),
            WorkspacePathSpec("derived", WorkspaceStateClass.DERIVED),
            WorkspacePathSpec("cache", WorkspaceStateClass.CACHE),
            WorkspacePathSpec("tmp", WorkspaceStateClass.DISPOSABLE),
            WorkspacePathSpec(".seraph-synthetic-workspace", WorkspaceStateClass.DISPOSABLE),
        ),
        external_references=(
            ExternalReferenceSpec("screen-capture", ExternalReferencePolicy.CONSENTED_LOGICAL_ROOT),
            ExternalReferenceSpec("operator-input", ExternalReferencePolicy.PAIRED_EDGE_REFERENCE),
        ),
        expected_database_objects=tuple(
            expected_objects
            or (
                WorkspaceDatabaseObjectSpec("messages", "table", WorkspaceStateClass.CANONICAL),
                WorkspaceDatabaseObjectSpec("sessions", "table", WorkspaceStateClass.CANONICAL),
                WorkspaceDatabaseObjectSpec("ix_messages_session_id", "index", WorkspaceStateClass.DERIVED),
            )
        ),
    )


def _make_workspace(tmp_path: Path) -> tuple[Path, WorkspaceConfig]:
    root = tmp_path / "synthetic"
    root.mkdir()
    (root / ".seraph-synthetic-workspace").write_bytes(b"seraph-synthetic-workspace-v1\n")
    (root / "soul.md").write_text("# Synthetic operator\n", encoding="utf-8")
    (root / "extensions").mkdir()
    (root / "extensions" / "readme.txt").write_text("bounded", encoding="utf-8")
    (root / ".vault-key").write_text("SUPER-SECRET-KEY", encoding="utf-8")
    (root / "derived").mkdir()
    (root / "derived" / "fts.index").write_text("derived", encoding="utf-8")
    (root / "cache").mkdir()
    (root / "cache" / "screen.cache").write_text("cache", encoding="utf-8")
    (root / "tmp").mkdir()
    (root / "tmp" / "run.log").write_text("disposable", encoding="utf-8")
    with sqlite3.connect(root / "seraph.db") as connection:
        connection.executescript(
            """
            PRAGMA foreign_keys=ON;
            CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT NOT NULL);
            CREATE TABLE messages (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL REFERENCES sessions(id),
                role TEXT NOT NULL,
                content TEXT NOT NULL
            );
            CREATE INDEX ix_messages_session_id ON messages(session_id);
            INSERT INTO sessions(id, title) VALUES ('s1', 'first');
            INSERT INTO messages(id, session_id, role, content)
                VALUES ('m1', 's1', 'user', 'SENTINEL-DB-CONTENT');
            """
        )
    return root, _config(root)


def test_manifest_is_deterministic_redacted_and_explicit(tmp_path):
    root, config = _make_workspace(tmp_path)
    registry = WorkspaceStateRegistry(config)

    first = registry.build_manifest()
    second = registry.build_manifest()
    encoded = registry.build_manifest_json()

    assert first == second
    assert encoded == json.dumps(first, sort_keys=True, separators=(",", ":"))
    assert str(root) not in encoded
    assert "SUPER-SECRET-KEY" not in encoded
    assert "SENTINEL-DB-CONTENT" not in encoded
    assert first["manifest_sha256"]
    assert first["workspace_version"] == 1
    assert first["database"]["table_count"] == 2
    assert first["database"]["row_count"] == 2
    assert first["database"]["schema_fingerprint"]
    assert first["database"]["operator_contracts"]["work_board_routine_binding"] == {
        "schema_version": "seraph.work-board-routine-binding.v1",
        "table_name": "work_board_routine_bindings",
        "state_class": "canonical",
        "backup_scope": "canonical_sqlite",
        "present": False,
    }
    assert {item["state_class"] for item in first["database"]["tables"]} == {"canonical"}
    assert first["counts"]["external_references"] == 2
    assert [item["reference_id"] for item in first["external_references"]] == [
        "operator-input",
        "screen-capture",
    ]
    database_entry = next(item for item in first["entries"] if item["logical_path"] == "seraph.db")
    secret_entry = next(item for item in first["entries"] if item["logical_path"] == ".vault-key")
    assert database_entry["digest_scope"] == "redacted_metadata"
    assert secret_entry["digest_scope"] == "redacted_metadata"


def test_schema_fingerprint_is_content_independent_but_detects_schema_change(tmp_path):
    root, config = _make_workspace(tmp_path)
    registry = WorkspaceStateRegistry(config)
    baseline = registry.build_manifest()["database"]

    with sqlite3.connect(root / "seraph.db") as connection:
        connection.execute("INSERT INTO messages(id, session_id, role, content) VALUES (?, ?, ?, ?)", ("m2", "s1", "assistant", "different"))
        connection.commit()
    rows_changed = registry.build_manifest()["database"]
    assert rows_changed["schema_fingerprint"] == baseline["schema_fingerprint"]
    assert rows_changed["row_count"] == baseline["row_count"] + 1

    with sqlite3.connect(root / "seraph.db") as connection:
        connection.execute("ALTER TABLE messages ADD COLUMN metadata TEXT")
        connection.commit()
    schema_changed = registry.build_manifest()["database"]
    assert schema_changed["schema_fingerprint"] != baseline["schema_fingerprint"]


def test_unknown_files_and_symlinks_fail_closed(tmp_path):
    root, config = _make_workspace(tmp_path)
    (root / "unexpected.txt").write_text("not declared", encoding="utf-8")
    with pytest.raises(UnknownWorkspacePathError, match="unknown"):
        WorkspaceStateRegistry(config).build_manifest()

    (root / "unexpected.txt").unlink()
    (root / "extensions" / "escape").symlink_to(tmp_path / "outside", target_is_directory=True)
    with pytest.raises(UnsupportedWorkspaceEntryError, match="symlink"):
        WorkspaceStateRegistry(config).build_manifest()


def test_root_and_declared_path_safety(tmp_path):
    root, config = _make_workspace(tmp_path)
    linked_root = tmp_path / "linked"
    linked_root.symlink_to(root, target_is_directory=True)
    linked_config = _config(linked_root)
    with pytest.raises(UnsupportedWorkspaceEntryError):
        WorkspaceStateRegistry(linked_config).build_manifest()

    for unsafe in ("../outside", "/tmp/outside", "C:/outside", "~/outside", "file:///outside", "bad\x00path"):
        with pytest.raises(WorkspaceStateError):
            WorkspacePathSpec(unsafe, WorkspaceStateClass.CANONICAL)
    with pytest.raises(WorkspaceStateError):
        ExternalReferenceSpec("capture", "/host/private/screens")
    with pytest.raises(WorkspaceStateError):
        ExternalReferenceSpec("capture", "SENTINEL-SECRET-POLICY")
    with pytest.raises(WorkspaceStateError):
        ExternalReferenceSpec("secret-key", ExternalReferencePolicy.CONSENTED_LOGICAL_ROOT)
    with pytest.raises(WorkspaceStateError):
        WorkspacePathSpec("external", WorkspaceStateClass.EXTERNAL_REFERENCE)
    with pytest.raises(WorkspaceStateError, match="recovery secrets"):
        WorkspacePathSpec(".vault-key", WorkspaceStateClass.SECRET_RECOVERY, required=False)
    with pytest.raises(WorkspaceStateError):
        WorkspaceIdentity("synthetic-secret-key", root)


def test_database_is_read_only_and_missing_database_is_not_created(tmp_path):
    root, config = _make_workspace(tmp_path)
    database = root / "seraph.db"
    database.unlink()
    with pytest.raises(WorkspaceStateError, match="missing"):
        WorkspaceStateRegistry(config).build_manifest()
    assert not database.exists()


def test_configuration_rejects_ambiguous_roots_and_unknown_database_objects(tmp_path):
    root, _ = _make_workspace(tmp_path)
    with pytest.raises(AmbiguousWorkspaceRootsError):
        WorkspaceConfig(
            identity=WorkspaceIdentity("synthetic-test", root),
            declared_paths=(
                WorkspacePathSpec("seraph.db", WorkspaceStateClass.CANONICAL),
                WorkspacePathSpec("seraph.db", WorkspaceStateClass.DERIVED),
            ),
        )

    config = _config(
        root,
        expected_objects=(
            WorkspaceDatabaseObjectSpec("messages", "table", WorkspaceStateClass.CANONICAL),
            WorkspaceDatabaseObjectSpec("sessions", "table", WorkspaceStateClass.CANONICAL),
        ),
    )
    with pytest.raises(UnknownWorkspacePathError, match="SQLite"):
        WorkspaceStateRegistry(config).build_manifest()

    type_mismatch = _config(
        root,
        expected_objects=(
            WorkspaceDatabaseObjectSpec("messages", "view", WorkspaceStateClass.CANONICAL),
            WorkspaceDatabaseObjectSpec("sessions", "table", WorkspaceStateClass.CANONICAL),
            WorkspaceDatabaseObjectSpec("ix_messages_session_id", "index", WorkspaceStateClass.DERIVED),
        ),
    )
    with pytest.raises(WorkspaceStateError, match="type mismatch"):
        WorkspaceStateRegistry(type_mismatch).build_manifest()


def test_inventory_does_not_use_global_settings_or_materialize_external_roots(tmp_path, monkeypatch):
    root, config = _make_workspace(tmp_path)
    sentinel = tmp_path / "global-settings-must-not-change"
    monkeypatch.setenv("WORKSPACE_DIR", str(sentinel))
    manifest = WorkspaceStateRegistry(config).build_manifest()
    assert not sentinel.exists()
    assert "screen-capture" in {item["reference_id"] for item in manifest["external_references"]}


def test_only_marked_synthetic_roots_are_read(tmp_path):
    root = tmp_path / "unmarked"
    root.mkdir()
    (root / "secret.txt").write_text("must not be read", encoding="utf-8")
    config = _config(root)
    with pytest.raises(WorkspaceStateError, match="synthetic workspace marker"):
        WorkspaceStateRegistry(config).build_manifest()

    production_config = WorkspaceConfig(
        identity=WorkspaceIdentity("workspace-primary", root, WorkspaceRootKind.PRODUCTION),
        declared_paths=(WorkspacePathSpec("seraph.db", WorkspaceStateClass.CANONICAL),),
    )
    with pytest.raises(UnknownWorkspacePathError, match="unknown"):
        WorkspaceStateRegistry(production_config).build_manifest()


def test_more_link_and_path_forms_fail_closed(tmp_path):
    root, config = _make_workspace(tmp_path)
    (root / "linked-file").symlink_to(root / "soul.md")
    with pytest.raises(UnsupportedWorkspaceEntryError, match="symlink"):
        WorkspaceStateRegistry(config).build_manifest()

    linked_parent = tmp_path / "linked-parent"
    linked_parent.symlink_to(root, target_is_directory=True)
    with pytest.raises(UnsupportedWorkspaceEntryError):
        WorkspaceStateRegistry(_config(linked_parent)).build_manifest()

    for unsafe in ("//server/share", "\\\\server\\share", "file://server/share"):
        with pytest.raises(WorkspaceStateError):
            WorkspacePathSpec(unsafe, WorkspaceStateClass.CANONICAL)


def test_runtime_registry_binds_existing_persistence_roots_without_scanning(tmp_path):
    registry = canonical_workspace_registry(tmp_path)

    assert canonical_workspace_database_path(tmp_path) == tmp_path / "seraph.db"
    assert registry.classify_path("seraph.db") is WorkspaceStateClass.CANONICAL
    assert registry.classify_path("artifacts/reports/daily.md") is WorkspaceStateClass.CANONICAL
    assert registry.classify_path("lance/memories") is WorkspaceStateClass.DERIVED
    assert registry.classify_path(".vault-key") is WorkspaceStateClass.SECRET_RECOVERY
    # #1141: runtime-written status and pre-#1141 settings temps are optional
    # cache (never archived, never refused by restore) and read-only to agents.
    for runtime_written in ("daemon-status.json", "background-inference-settings.tmp", "model-fabric-settings.tmp"):
        assert registry.classify_path(runtime_written) is WorkspaceStateClass.CACHE
        assert registry.path_spec(runtime_written).required is False
        assert registry.agent_workspace_access(runtime_written) is AgentWorkspaceAccess.READ_ONLY
    with pytest.raises(UnknownWorkspacePathError):
        registry.classify_path("backup-archive.tar")
    calendar_spec = next(
        spec for spec in registry.config.declared_paths if spec.logical_path == "google_calendar_token.json"
    )
    assert calendar_spec.state_class is WorkspaceStateClass.SECRET
    assert calendar_spec.required is False


def test_runtime_registry_declares_the_near_tee_atomic_staging_files(tmp_path):
    """#1186: a crash-left ``.<name>.<pid>.tmp`` of a NEAR TEE writer is optional cache."""
    registry = canonical_workspace_registry(tmp_path)
    for name in ("near-tee-catalog-receipts.json", "near-tee-catalog-observations.json",
                 "near-tee-credential-binding.json",
                 # #1141: the settings writers that stage in the workspace root.
                 "background-inference-settings.json", "model-fabric-settings.json",
                 "screen-analysis-settings.json",
                 # #1138: the extension state writers.
                 "extensions-state.json"):
        staging = f".{name}.4242.tmp"
        assert registry.classify_path(staging) is WorkspaceStateClass.CACHE
        assert registry.path_spec(staging).required is False
        assert registry.agent_workspace_access(staging) is AgentWorkspaceAccess.READ_ONLY
    # Only the declared targets and only the exact ``.<name>.<pid>.tmp`` shape.
    for unknown in (".mcp-servers.json.4242.tmp", "screen-analysis-settings.tmp",
                    ".near-tee-catalog-receipts.json.tmp",
                    ".near-tee-catalog-receipts.json.42a.tmp", "near-tee-catalog-receipts.json.4242.tmp",
                    "projects/.near-tee-catalog-receipts.json.4242.tmp"):
        with pytest.raises(UnknownWorkspacePathError):
            registry.classify_path(unknown)
    with pytest.raises(WorkspaceStateError):
        WorkspaceConfig(identity=registry.config.identity, declared_paths=registry.config.declared_paths,
                        atomic_staging_targets=("not-declared.json",))


@pytest.mark.parametrize(
    ("logical_path", "expected"),
    [
        (".vault-key", AgentWorkspaceAccess.DENIED),
        ("google_calendar_token.json", AgentWorkspaceAccess.DENIED),
        ("seraph.db", AgentWorkspaceAccess.DENIED),
        ("seraph.db-wal", AgentWorkspaceAccess.DENIED),
        ("seraph.db-shm", AgentWorkspaceAccess.DENIED),
        ("seraph.db-journal", AgentWorkspaceAccess.DENIED),
        ("mcp-servers.json", AgentWorkspaceAccess.DENIED),
        ("seraph.plugins.yaml", AgentWorkspaceAccess.DENIED),
        ("stdio-proxies.json", AgentWorkspaceAccess.DENIED),
        (".VAULT-KEY", AgentWorkspaceAccess.DENIED),
        ("Seraph.DB-Wal", AgentWorkspaceAccess.DENIED),
        (".vault-\u212aey", AgentWorkspaceAccess.DENIED),
        ("artifacts/mail/private/message.json", AgentWorkspaceAccess.DENIED),
        ("artifacts/mail/summary.md", AgentWorkspaceAccess.READ_WRITE),
        ("starter-packs.json", AgentWorkspaceAccess.READ_ONLY),
        ("extensions-state.json", AgentWorkspaceAccess.READ_ONLY),
        ("model-fabric-settings.json", AgentWorkspaceAccess.READ_ONLY),
        ("extensions/pack/manifest.yaml", AgentWorkspaceAccess.READ_ONLY),
        ("daemon-status.json", AgentWorkspaceAccess.READ_ONLY),
        ("background-inference-status.json", AgentWorkspaceAccess.READ_ONLY),
        ("lance/memories", AgentWorkspaceAccess.READ_ONLY),
        ("cache/entry", AgentWorkspaceAccess.READ_ONLY),
        ("notes/today.md", AgentWorkspaceAccess.READ_WRITE),
        ("plans/q4.md", AgentWorkspaceAccess.READ_WRITE),
        ("reports/weekly.md", AgentWorkspaceAccess.READ_WRITE),
        ("artifacts/reports/daily.md", AgentWorkspaceAccess.READ_WRITE),
        ("soul.md", AgentWorkspaceAccess.READ_WRITE),
        ("tmp/scratch", AgentWorkspaceAccess.READ_WRITE),
        ("projects/app/main.py", AgentWorkspaceAccess.READ_WRITE),
        ("my-seraph.db", AgentWorkspaceAccess.READ_WRITE),
        ("seraph.dbx", AgentWorkspaceAccess.DENIED),
        ("seraph.db.bak", AgentWorkspaceAccess.DENIED),
        (".vault-key.old", AgentWorkspaceAccess.DENIED),
        ("google_calendar_token.json.bak", AgentWorkspaceAccess.DENIED),
        ("evolution/runtime-state.json", AgentWorkspaceAccess.READ_ONLY),
        (".seraph-extension-lifecycle.lock", AgentWorkspaceAccess.READ_ONLY),
        ("extensions-state.json.lock", AgentWorkspaceAccess.READ_ONLY),
        ("skills-config.json", AgentWorkspaceAccess.READ_ONLY),
        ("workflows-config.json", AgentWorkspaceAccess.READ_ONLY),
        ("project-watch/owner__project.txt", AgentWorkspaceAccess.READ_ONLY),
        (".browser-task-lane.lock", AgentWorkspaceAccess.READ_ONLY),
        (".repo-repair-execution.lock", AgentWorkspaceAccess.READ_ONLY),
        (".seraph-workspace-maintenance.lock", AgentWorkspaceAccess.READ_ONLY),
        ("artifacts/tool-package-runtime/profile/state.json", AgentWorkspaceAccess.READ_ONLY),
        ("background-inference-settings.json", AgentWorkspaceAccess.READ_ONLY),
        # #1130 slice 3: the operator allow-list is Settings-owned; agents cannot widen it.
        ("agent-network-settings.json", AgentWorkspaceAccess.READ_ONLY),
        ("notes/../seraph.db", AgentWorkspaceAccess.DENIED),
        ("/seraph.db", AgentWorkspaceAccess.DENIED),
    ],
)
def test_runtime_registry_agent_access_follows_state_classes(tmp_path, logical_path, expected):
    assert canonical_workspace_registry(tmp_path).agent_workspace_access(logical_path) is expected


def test_canonical_agent_access_classifies_resolved_paths(tmp_path):
    root = tmp_path.resolve()

    assert canonical_agent_workspace_access(root, root / ".vault-key") is AgentWorkspaceAccess.DENIED
    assert canonical_agent_workspace_access(root, root / "notes" / "a.md") is AgentWorkspaceAccess.READ_WRITE
    assert canonical_agent_workspace_access(root, root) is AgentWorkspaceAccess.READ_WRITE
    assert canonical_agent_workspace_access(root, root.parent / "elsewhere") is AgentWorkspaceAccess.DENIED


def test_canonical_agent_access_matches_aliases_by_file_identity(tmp_path):
    root = tmp_path.resolve()
    (root / ".vault-key").write_text("key\n", encoding="utf-8")
    (root / "notes").mkdir()
    (root / "notes" / "alias.md").hardlink_to(root / ".vault-key")
    (root / "notes" / "plain.md").write_text("ok\n", encoding="utf-8")

    assert canonical_agent_workspace_access(root, root / "notes" / "alias.md") is AgentWorkspaceAccess.DENIED
    assert canonical_agent_workspace_access(root, root / "notes" / "plain.md") is AgentWorkspaceAccess.READ_WRITE


def test_artifact_persistence_consumes_runtime_registry(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))

    record = build_artifact_record(
        file_path="artifacts/reports/progress.md",
        producer="workflow",
        content="bounded report",
    )

    assert record["workspace_state_class"] == WorkspaceStateClass.CANONICAL.value
    assert record["workspace_state_status"] == "classified"


def _production_config(root: Path) -> WorkspaceConfig:
    return WorkspaceConfig(
        identity=WorkspaceIdentity("workspace-primary", root, WorkspaceRootKind.PRODUCTION),
        declared_paths=(
            WorkspacePathSpec("seraph.db", WorkspaceStateClass.CANONICAL),
            WorkspacePathSpec("artifacts", WorkspaceStateClass.CANONICAL),
            WorkspacePathSpec("derived", WorkspaceStateClass.DERIVED),
            WorkspacePathSpec("cache", WorkspaceStateClass.CACHE),
            WorkspacePathSpec("secret.bin", WorkspaceStateClass.SECRET),
            WorkspacePathSpec("tmp", WorkspaceStateClass.DISPOSABLE),
        ),
    )


def _make_production_workspace(tmp_path: Path) -> tuple[Path, WorkspaceConfig]:
    root = tmp_path / "production"
    root.mkdir()
    (root / "artifacts").mkdir()
    (root / "artifacts" / "report.md").write_text("canonical report", encoding="utf-8")
    (root / "derived").mkdir()
    (root / "derived" / "vectors.idx").write_text("rebuildable", encoding="utf-8")
    (root / "cache").mkdir()
    (root / "cache" / "screen.cache").write_text("cache", encoding="utf-8")
    (root / "secret.bin").write_text("PRODUCTION-SECRET-SENTINEL", encoding="utf-8")
    (root / "tmp").mkdir()
    with sqlite3.connect(root / "seraph.db") as connection:
        connection.executescript(
            """
            CREATE TABLE records (
                id TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT 'DATABASE-DEFAULT-SECRET-SENTINEL'
            );
            CREATE INDEX ix_records_value ON records(value);
            INSERT INTO records(id, value) VALUES ('r1', 'DATABASE-SECRET-SENTINEL');
            """
        )
    return root, _production_config(root)


def _with_inventory_limits(config: WorkspaceConfig, **limits: int) -> WorkspaceConfig:
    return WorkspaceConfig(
        identity=config.identity,
        declared_paths=config.declared_paths,
        database_path=config.database_path,
        workspace_version=config.workspace_version,
        external_references=config.external_references,
        expected_database_objects=config.expected_database_objects,
        **limits,
    )


def test_production_inventory_is_explicit_redacted_and_deterministic(tmp_path):
    root, config = _make_production_workspace(tmp_path)
    registry = WorkspaceStateRegistry(config)

    first = registry.build_manifest()
    second = registry.build_manifest()
    receipt = registry.build_inventory_receipt()
    encoded = registry.build_manifest_json()

    assert first == second
    assert encoded == json.dumps(first, sort_keys=True, separators=(",", ":"))
    assert first["root_kind"] == WorkspaceRootKind.PRODUCTION.value
    assert first["inventory_limits"]["max_entries"] == config.max_entries
    assert first["inventory_limits"]["max_depth"] == config.max_depth
    assert receipt["inventory_limits"]["max_total_bytes"] == config.max_total_bytes
    assert first["inventory"]["status"] == "ready"
    assert first["inventory"]["missing_declared_paths"] == []
    assert first["inventory"]["state_roles"][WorkspaceStateClass.CANONICAL.value] == "canonical_payload"
    assert first["inventory"]["state_roles"][WorkspaceStateClass.DERIVED.value] == "rebuildable"
    assert first["inventory"]["state_roles"][WorkspaceStateClass.CACHE.value] == "cache"
    assert first["inventory"]["state_roles"][WorkspaceStateClass.SECRET.value] == "secret"
    assert str(root) not in encoded
    assert "PRODUCTION-SECRET-SENTINEL" not in encoded
    assert "DATABASE-SECRET-SENTINEL" not in encoded
    assert "DATABASE-DEFAULT-SECRET-SENTINEL" not in encoded
    secret_entry = next(item for item in first["entries"] if item["logical_path"] == "secret.bin")
    assert secret_entry["state_class"] == WorkspaceStateClass.SECRET.value
    assert secret_entry["state_role"] == "secret"
    assert secret_entry["digest_scope"] == "redacted_metadata"
    assert receipt["status"] == "ready"
    assert receipt["operator_status"] == "workspace_inventory_ready"
    assert receipt["secret_values_included"] is False
    assert receipt["manifest_sha256"] == first["manifest_sha256"]


def _assert_inventory_limit_blocked(
    root: Path,
    config: WorkspaceConfig,
    *,
    limit_name: str,
    reason_code: str,
) -> None:
    registry = WorkspaceStateRegistry(config)
    with pytest.raises(WorkspaceInventoryLimitError) as raised:
        registry.build_manifest()
    assert raised.value.limit_name == limit_name
    receipt = registry.build_inventory_receipt()
    assert receipt["status"] == "blocked"
    assert receipt["operator_status"] == "workspace_inventory_blocked"
    assert receipt["blocked_reasons"] == [reason_code]
    assert receipt["limit_breach"]["name"] == limit_name
    assert receipt["limit_breach"]["configured"] == getattr(config, limit_name)
    encoded = json.dumps(receipt, sort_keys=True)
    assert str(root) not in encoded
    assert "PRODUCTION-SECRET-SENTINEL" not in encoded


def test_production_inventory_bounds_entry_count_without_unbounded_walk(tmp_path):
    root, config = _make_production_workspace(tmp_path)
    bounded = _with_inventory_limits(config, max_entries=3)

    _assert_inventory_limit_blocked(
        root,
        bounded,
        limit_name="max_entries",
        reason_code="workspace_inventory_entry_limit_exceeded",
    )


def test_production_inventory_bounds_path_depth(tmp_path):
    root, config = _make_production_workspace(tmp_path)
    (root / "artifacts" / "deep" / "inside").mkdir(parents=True)
    (root / "artifacts" / "deep" / "inside" / "payload.txt").write_text(
        "bounded",
        encoding="utf-8",
    )
    bounded = _with_inventory_limits(config, max_depth=2)

    _assert_inventory_limit_blocked(
        root,
        bounded,
        limit_name="max_depth",
        reason_code="workspace_inventory_depth_limit_exceeded",
    )


def test_production_inventory_bounds_total_file_bytes(tmp_path):
    root, config = _make_production_workspace(tmp_path)
    bounded = _with_inventory_limits(config, max_total_bytes=1)

    _assert_inventory_limit_blocked(
        root,
        bounded,
        limit_name="max_total_bytes",
        reason_code="workspace_inventory_total_bytes_limit_exceeded",
    )


def test_production_inventory_bounds_per_file_hashing(tmp_path):
    root, config = _make_production_workspace(tmp_path)
    bounded = _with_inventory_limits(config, max_file_bytes=1)

    _assert_inventory_limit_blocked(
        root,
        bounded,
        limit_name="max_file_bytes",
        reason_code="workspace_inventory_file_bytes_limit_exceeded",
    )


def test_production_inventory_reports_missing_declared_paths_as_degraded(tmp_path):
    root, config = _make_production_workspace(tmp_path)
    config = WorkspaceConfig(
        identity=config.identity,
        declared_paths=(*config.declared_paths, WorkspacePathSpec("optional", WorkspaceStateClass.DERIVED)),
    )

    manifest = WorkspaceStateRegistry(config).build_manifest()
    receipt = WorkspaceStateRegistry(config).build_inventory_receipt()

    assert manifest["inventory"] == {
        "status": "degraded",
        "missing_declared_paths": ["optional"],
        "state_roles": manifest["inventory"]["state_roles"],
        "required_secret_paths": ["secret.bin"],
        "optional_secret_paths": [],
    }
    assert receipt["status"] == "degraded"
    assert receipt["operator_status"] == "workspace_inventory_degraded"
    assert receipt["missing_declared_paths"] == ["optional"]
    assert receipt["degraded_reasons"] == ["declared_paths_missing"]
    assert receipt["blocked_reasons"] == []


def test_production_inventory_allows_missing_optional_secret_without_degrading(tmp_path):
    root, config = _make_production_workspace(tmp_path)
    config = WorkspaceConfig(
        identity=config.identity,
        declared_paths=(*config.declared_paths, WorkspacePathSpec("optional-token.json", WorkspaceStateClass.SECRET, required=False)),
    )

    manifest = WorkspaceStateRegistry(config).build_manifest()
    receipt = WorkspaceStateRegistry(config).build_inventory_receipt()

    # An absent optional credential is the normal default, not degradation.
    assert manifest["inventory"]["status"] == "ready"
    assert manifest["inventory"]["missing_declared_paths"] == []
    assert manifest["inventory"]["required_secret_paths"] == ["secret.bin"]
    assert manifest["inventory"]["optional_secret_paths"] == ["optional-token.json"]
    assert receipt["status"] == "ready"
    assert receipt["required_secret_paths"] == ["secret.bin"]
    assert receipt["optional_secret_paths"] == ["optional-token.json"]


def test_production_inventory_blocks_missing_secret_declarations(tmp_path):
    root, config = _make_production_workspace(tmp_path)
    (root / "secret.bin").unlink()
    registry = WorkspaceStateRegistry(config)

    with pytest.raises(WorkspaceStateError, match="required secret workspace path"):
        registry.build_manifest()
    receipt = registry.build_inventory_receipt()

    assert receipt["status"] == "blocked"
    assert receipt["operator_status"] == "workspace_inventory_blocked"
    assert receipt["blocked_reasons"] == ["required_secret_missing"]
    assert receipt["manifest"] is None
    assert receipt["missing_declared_paths"] == []


def test_production_inventory_blocks_unknown_entries_and_symlink_escape(tmp_path):
    root, config = _make_production_workspace(tmp_path)
    registry = WorkspaceStateRegistry(config)

    (root / "unexpected.txt").write_text("outside approved roots", encoding="utf-8")
    with pytest.raises(UnknownWorkspacePathError, match="unknown"):
        registry.build_manifest()
    blocked_unknown = registry.build_inventory_receipt()
    assert blocked_unknown["status"] == "blocked"
    assert blocked_unknown["operator_status"] == "workspace_inventory_blocked"
    assert blocked_unknown["blocked_reasons"] == ["unknown_workspace_path"]
    assert str(root) not in json.dumps(blocked_unknown, sort_keys=True)

    (root / "unexpected.txt").unlink()
    outside = tmp_path / "outside"
    outside.write_text("SYMLINK-SECRET-SENTINEL", encoding="utf-8")
    (root / "artifacts" / "escape").symlink_to(outside)
    with pytest.raises(UnsupportedWorkspaceEntryError, match="symlink"):
        registry.build_manifest()
    blocked_symlink = registry.build_inventory_receipt()
    assert blocked_symlink["status"] == "blocked"
    assert blocked_symlink["blocked_reasons"] == ["unsupported_or_symlink_entry"]
    assert "SYMLINK-SECRET-SENTINEL" not in json.dumps(blocked_symlink, sort_keys=True)


def test_production_inventory_requires_a_real_explicit_root(tmp_path):
    missing_root = tmp_path / "unknown-production-root"
    config = WorkspaceConfig(
        identity=WorkspaceIdentity("workspace-primary", missing_root, WorkspaceRootKind.PRODUCTION),
        declared_paths=(WorkspacePathSpec("seraph.db", WorkspaceStateClass.CANONICAL),),
    )
    receipt = WorkspaceStateRegistry(config).build_inventory_receipt()

    assert receipt["status"] == "blocked"
    assert receipt["blocked_reasons"] == ["workspace_root_invalid"]
    assert receipt["manifest"] is None
    assert str(missing_root) not in json.dumps(receipt, sort_keys=True)
    first_helper_receipt = production_workspace_inventory(missing_root)
    second_helper_receipt = production_workspace_inventory(missing_root)
    assert first_helper_receipt["status"] == "blocked"
    assert first_helper_receipt["blocked_reasons"] == ["workspace_root_invalid"]
    assert first_helper_receipt["receipt_id"] == second_helper_receipt["receipt_id"]

    linked_root = tmp_path / "linked-production-root"
    linked_root.symlink_to(tmp_path / "missing-target", target_is_directory=True)
    linked_receipt = production_workspace_inventory(linked_root)
    assert linked_receipt["status"] == "blocked"
    assert linked_receipt["blocked_reasons"] == ["unsupported_or_symlink_entry"]
    assert str(linked_root) not in json.dumps(linked_receipt, sort_keys=True)


def test_optional_paths_are_not_missing_or_degraded_when_absent(tmp_path):
    root, config = _make_production_workspace(tmp_path)
    production = WorkspaceConfig(identity=config.identity, declared_paths=(*config.declared_paths,
        WorkspacePathSpec("optional-settings.json", WorkspaceStateClass.CANONICAL, required=False)))
    assert WorkspaceStateRegistry(production).build_manifest()["inventory"]["missing_declared_paths"] == []
    synthetic_root, synthetic = _make_workspace(tmp_path)
    # A synthetic fixture root does not need optional files either.
    optional = WorkspaceConfig(identity=synthetic.identity, declared_paths=(*synthetic.declared_paths,
        WorkspacePathSpec("optional-settings.json", WorkspaceStateClass.CANONICAL, required=False)),
        external_references=synthetic.external_references, expected_database_objects=synthetic.expected_database_objects)
    manifest = WorkspaceStateRegistry(optional).build_manifest()
    assert "optional-settings.json" not in {entry["logical_path"] for entry in manifest["entries"]}
    with pytest.raises(WorkspaceStateError):
        WorkspacePathSpec(".vault-key", WorkspaceStateClass.SECRET_RECOVERY, required=False)


# Literal path components that follow a non-root base (for example the
# extensions package root) rather than the workspace root itself.
_NESTED_LITERALS = frozenset({"manifest.yaml"})


def test_every_literal_workspace_root_writer_is_declared(tmp_path):
    """Regression guard: a new top-level workspace writer must be registered.

    An undeclared top-level entry makes every production backup fail with
    workspace_state_invalid (unknown_workspace_path), so scan the backend for
    paths joined directly onto the workspace root and classify each one.
    """
    import re
    pattern = re.compile(r'workspace_dir(?:\)|\b)(?:\)?\.expanduser\(\))?(?:\.resolve\(\))?\)?\s*(?:/|,)\s*f?["\']([^"\'{}]+?)["\'/]')
    source_root = Path(__file__).resolve().parents[1] / "src"
    found: dict[str, str] = {}
    for path in source_root.rglob("*.py"):
        if "evals" in path.relative_to(source_root).parts:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for match in pattern.finditer(line):
                found.setdefault(match.group(1).split("/")[0], f"{path.relative_to(source_root)}:{number}")
    assert {".seraph-extension-lifecycle.lock", "evolution", "background-inference-settings.json"} <= set(found)
    registry = canonical_workspace_registry(str(tmp_path))
    unknown = []
    for name, location in sorted(found.items()):
        if name in _NESTED_LITERALS:
            continue
        try:
            registry.classify_path(name)
        except UnknownWorkspacePathError:
            unknown.append(f"{name} ({location})")
    assert unknown == [], "undeclared workspace root writers: " + ", ".join(unknown)
