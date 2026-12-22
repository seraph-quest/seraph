"""Contract tests for single-source VERSION, src.version, check_versions.py, and bump_version.py (#1738)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from src.version import SERAPH_BUILD_ID, SERAPH_RELEASE_TAG, SERAPH_VERSION, resolve_seraph_version

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = ROOT / "scripts"


def _load_script(name: str):
    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_test_{name}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _seed_minimal_repo(root: Path, version: str = "2026.12.6") -> None:
    (root / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    (root / "backend").mkdir(parents=True, exist_ok=True)
    (root / "backend/pyproject.toml").write_text(
        f'[project]\nname = "backend"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    (root / "backend/uv.lock").write_text(
        f'[[package]]\nname = "backend"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    (root / "backend/src/api").mkdir(parents=True, exist_ok=True)
    (root / "backend/src/app.py").write_text("version=SERAPH_VERSION\n", encoding="utf-8")
    (root / "backend/src/api/operator.py").write_text(
        '{"version": SERAPH_VERSION, "build_id": SERAPH_BUILD_ID}\n',
        encoding="utf-8",
    )
    for rel in (
        "frontend/package.json",
        "packages/pixel-ui/package.json",
        "seraph-rs/apps/seraph-app/package.json",
        "seraph-rs/apps/seraph-app/src-tauri/tauri.conf.json",
    ):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"name": "pkg", "version": version}, indent=2) + "\n", encoding="utf-8")

    npm_locks = (
        ("frontend/package-lock.json", "../packages/pixel-ui"),
        ("packages/pixel-ui/package-lock.json", None),
        ("seraph-rs/apps/seraph-app/package-lock.json", "../../../packages/pixel-ui"),
    )
    for rel, linked_key in npm_locks:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        pkgs: dict[str, dict[str, str]] = {"": {"version": version}}
        if linked_key is not None:
            pkgs[linked_key] = {"version": version}
        p.write_text(json.dumps({"version": version, "packages": pkgs}, indent=2) + "\n", encoding="utf-8")

    release_ts = root / "frontend/src/config/release.ts"
    release_ts.parent.mkdir(parents=True, exist_ok=True)
    release_ts.write_text(f'export const SERAPH_RELEASE_VERSION = "v{version}";\n', encoding="utf-8")

    fixture = root / "frontend/preview/fixtures/runtime_status.json"
    fixture.parent.mkdir(parents=True, exist_ok=True)
    fixture.write_text(
        json.dumps({"version": version, "build_id": f"SERAPH_PRIME_v{version}"}, indent=1) + "\n",
        encoding="utf-8",
    )

    coach_schema = root / "frontend/src/lib/coach.schema.json"
    coach_schema.parent.mkdir(parents=True, exist_ok=True)
    coach_schema.write_text(
        json.dumps({"info": {"title": "Seraph AI Assistant", "version": version}}, indent=2) + "\n",
        encoding="utf-8",
    )

    (root / "seraph-rs").mkdir(parents=True, exist_ok=True)
    (root / "seraph-rs/Cargo.toml").write_text(
        f'[workspace.package]\nversion = "{version}"\n',
        encoding="utf-8",
    )
    cargo_entries = "\n".join(
        f'[[package]]\nname = "{crate}"\nversion = "{version}"\n'
        for crate in ("seraph-app", "seraph-core", "seraph-daemon", "seraph-mcp-host", "seraph-protocol")
    )
    (root / "seraph-rs/Cargo.lock").write_text(cargo_entries, encoding="utf-8")


def test_real_repo_versions_are_in_sync() -> None:
    check_versions = _load_script("check_versions")
    canonical = check_versions.read_canonical_version(ROOT)
    assert check_versions.check_repo_versions(ROOT) == []
    assert SERAPH_VERSION == canonical
    assert SERAPH_RELEASE_TAG == f"v{canonical}"
    assert SERAPH_BUILD_ID == f"SERAPH_PRIME_v{canonical}"


def test_resolve_seraph_version_falls_back_to_pyproject_without_version_file(tmp_path: Path) -> None:
    backend_dir = tmp_path / "app"
    backend_dir.mkdir()
    (backend_dir / "pyproject.toml").write_text(
        '[project]\nname = "backend"\nversion = "2026.12.6"\n',
        encoding="utf-8",
    )
    assert resolve_seraph_version(repo_root=tmp_path, backend_root=backend_dir) == "2026.12.6"


def test_resolve_seraph_version_rejects_malformed_version_file(tmp_path: Path) -> None:
    (tmp_path / "VERSION").write_text("v2026.12.6\n", encoding="utf-8")
    backend_dir = tmp_path / "backend"
    backend_dir.mkdir()
    with pytest.raises(ValueError, match="Malformed VERSION file"):
        resolve_seraph_version(repo_root=tmp_path, backend_root=backend_dir)


def test_check_versions_detects_manifest_lockfile_fixture_and_hardcoded_drift(tmp_path: Path) -> None:
    check_versions = _load_script("check_versions")
    _seed_minimal_repo(tmp_path, "2026.12.6")
    assert check_versions.check_repo_versions(tmp_path) == []

    # Drift manifest, linked lockfile entry, fixture, coach schema, and hardcode literal
    (tmp_path / "frontend/package.json").write_text(
        json.dumps({"name": "pkg", "version": "2026.12.4"}) + "\n",
        encoding="utf-8",
    )
    fl = json.loads((tmp_path / "frontend/package-lock.json").read_text(encoding="utf-8"))
    fl["packages"]["../packages/pixel-ui"]["version"] = "0.1.0"
    (tmp_path / "frontend/package-lock.json").write_text(json.dumps(fl, indent=2) + "\n", encoding="utf-8")
    (tmp_path / "frontend/preview/fixtures/runtime_status.json").write_text(
        json.dumps({"version": "2026.12.4", "build_id": "SERAPH_PRIME_v2026.12.4"}) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "frontend/src/lib/coach.schema.json").write_text(
        json.dumps({"info": {"title": "Seraph AI Assistant", "version": "2026.12.4"}}) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "backend/src/app.py").write_text("version='2026.12.4'\n", encoding="utf-8")

    errors = check_versions.check_repo_versions(tmp_path)
    assert any("frontend/package.json" in err for err in errors)
    assert any("../packages/pixel-ui" in err for err in errors)
    assert any("runtime_status.json (version)" in err for err in errors)
    assert any("coach.schema.json (info.version)" in err for err in errors)
    assert any("backend/src/app.py" in err for err in errors)


def test_bump_version_updates_all_manifests_and_rejects_invalid_semver(tmp_path: Path) -> None:
    check_versions = _load_script("check_versions")
    bump_version = _load_script("bump_version")
    _seed_minimal_repo(tmp_path, "2026.12.6")

    bump_version.bump_repo_version(tmp_path, "2027.1.0")
    assert check_versions.read_canonical_version(tmp_path) == "2027.1.0"
    assert check_versions.check_repo_versions(tmp_path) == []

    with pytest.raises(ValueError, match="strict X.Y.Z"):
        bump_version.bump_repo_version(tmp_path, "v2027.01.0")
