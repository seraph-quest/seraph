"""Offline, deterministic release & repository hygiene tests (Item 2).

Complements ``test_s3b_installer_and_local_pack.py`` with targeted coverage for:
- ``scripts/package_release.py``: reproducibility, ``SHA256SUMS.txt`` sorting &
  verification, symlink refusal/exclusion, input validation, manifest accuracy,
  gzip/tar metadata normalization, and non-macOS ``hdiutil`` guard (zero network,
  zero ``hdiutil`` invocations).
- ``scripts/install_local.sh``: ``bash -n`` syntax validation, symlink refusals
  (workspace, env file, dangling env symlink, env parent, venv dir, venv parent,
  backups dir, in-workspace SQLite/metadata symlinks), atomic ``.env`` creation &
  preservation, ``--dry-run --yes-overwrite-env`` no-op, depth-2 SQLite backup
  and non-recursive backup exclusion, ``--uninstall`` symlink safety, and CLI
  argument validation.
- ``.github/workflows/pr-size-advisory.yml``: YAML structure, minimal
  permissions, zero third-party actions, and exact execution of the embedded
  Python diff-counter against a local temporary git repo.
"""

from __future__ import annotations

import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from types import ModuleType

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGER_SRC = REPO_ROOT / "scripts" / "package_release.py"
INSTALLER_SRC = REPO_ROOT / "scripts" / "install_local.sh"
ENV_TEMPLATE_SRC = REPO_ROOT / "env.dev.example"
PR_SIZE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "pr-size-advisory.yml"

_RUST_BINARY_NAMES: tuple[str, ...] = (
    "seraph-daemon",
    "seraph-mcp-host",
    "seraph-mcp-serve",
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_packager_module(copy_path: Path) -> ModuleType:
    module_name = f"seraph_packager_hygiene_{os.getpid()}"
    spec = importlib.util.spec_from_file_location(module_name, copy_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


def _make_source_tree(
    root: Path,
    *,
    include_rust_binaries: bool = False,
    include_pixel_ui_dist: bool = True,
) -> Path:
    src = root / "source"
    (src / "backend" / "src" / "pkg").mkdir(parents=True)
    (src / "backend" / "src" / "pkg" / "__init__.py").write_text('"""pkg"""\n', encoding="utf-8")
    (src / "backend" / "src" / "pkg" / "run.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(src / "backend" / "src" / "pkg" / "run.sh", 0o755)
    (src / "backend" / "config").mkdir(parents=True)
    (src / "backend" / "config" / "defaults.py").write_text("DEFAULT_PORT = 8004\n", encoding="utf-8")
    (src / "backend" / "pyproject.toml").write_text('[project]\nname = "seraph"\n', encoding="utf-8")
    (src / "backend" / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (src / "scripts").mkdir(parents=True)
    shutil.copyfile(INSTALLER_SRC, src / "scripts" / "install_local.sh")
    os.chmod(src / "scripts" / "install_local.sh", 0o755)
    shutil.copyfile(ENV_TEMPLATE_SRC, src / "env.dev.example")

    if include_pixel_ui_dist:
        (src / "packages" / "pixel-ui" / "dist").mkdir(parents=True)
        (src / "packages" / "pixel-ui" / "dist" / "index.js").write_text("export {};\n", encoding="utf-8")

    if include_rust_binaries:
        rust_dir = src / "seraph-rs" / "target" / "release"
        rust_dir.mkdir(parents=True)
        for name in _RUST_BINARY_NAMES:
            bin_path = rust_dir / name
            bin_path.write_text(f"#!/bin/sh\necho {name}\n", encoding="utf-8")
            os.chmod(bin_path, 0o755)
    return src


def _stage_installer_env(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path, Path, dict[str, str]]:
    """Copy install_local.sh into a synthetic temp repo with a fake uv shim."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "backend").mkdir(parents=True)
    installer = repo / "scripts" / "install_local.sh"
    shutil.copyfile(INSTALLER_SRC, installer)
    os.chmod(installer, 0o755)
    shutil.copyfile(ENV_TEMPLATE_SRC, repo / "env.dev.example")
    (repo / "backend" / "pyproject.toml").write_text('[project]\nname = "seraph-test"\n', encoding="utf-8")
    (repo / "backend" / "uv.lock").write_text("version = 1\n", encoding="utf-8")

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    uv_log = tmp_path / "uv.log"
    uv_shim = fake_bin / "uv"
    uv_shim.write_text(
        f"#!/usr/bin/env bash\nprintf 'VENV=%s ARGS=%s\\n' \"${{UV_PROJECT_ENVIRONMENT:-}}\" \"$*\" >> {shlex.quote(str(uv_log))}\n",
        encoding="utf-8",
    )
    os.chmod(uv_shim, 0o755)
    node_shim = fake_bin / "node"
    node_shim.write_text("#!/usr/bin/env bash\nprintf 'v24.13.1\\n'\n", encoding="utf-8")
    os.chmod(node_shim, 0o755)
    npm_shim = fake_bin / "npm"
    npm_shim.write_text("#!/usr/bin/env bash\nprintf '11.8.0\\n'\n", encoding="utf-8")
    os.chmod(npm_shim, 0o755)
    (fake_bin / "python3").symlink_to(sys.executable)

    workspace = tmp_path / "workspace"
    env_file = tmp_path / "config" / ".env.dev"
    venv_dir = tmp_path / "venv"
    child_env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin:/usr/local/bin",
        "HOME": str(tmp_path),
        "LC_ALL": "C",
    }
    return repo, installer, workspace, env_file, venv_dir, uv_log, child_env


def _run_installer(
    installer: Path,
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(installer), *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _assert_valid_checksums_file(output_dir: Path, checksums_path: Path) -> dict[str, str]:
    lines = [line for line in checksums_path.read_text(encoding="utf-8").splitlines() if line]
    assert lines, "SHA256SUMS.txt must not be empty"
    rel_names: list[str] = []
    entries: dict[str, str] = {}
    for line in lines:
        digest, rel_name = line.split("  ", 1)
        assert _SHA256_RE.fullmatch(digest), f"Invalid SHA-256 digest: {digest!r}"
        assert rel_name not in entries, f"Duplicate entry in SHA256SUMS.txt: {rel_name}"
        target = output_dir / rel_name
        assert target.is_file(), f"Checksum entry missing on disk: {target}"
        assert digest == _sha256_file(target), f"Checksum mismatch for {rel_name}"
        entries[rel_name] = digest
        rel_names.append(rel_name)
    assert rel_names == sorted(rel_names), "SHA256SUMS.txt entries must be sorted lexicographically"
    return entries


# ---------------------------------------------------------------------------
# 1. package_release.py: reproducibility, checksums, symlinks, validation
# ---------------------------------------------------------------------------


def test_package_release_reproducible_checksums_and_tar_metadata(tmp_path: Path) -> None:
    packager = tmp_path / "package_release.py"
    shutil.copyfile(PACKAGER_SRC, packager)
    src = _make_source_tree(tmp_path, include_rust_binaries=True)

    out1 = tmp_path / "out-a"
    out2 = tmp_path / "out-b"
    for out_dir in (out1, out2):
        res = subprocess.run(
            [
                sys.executable,
                str(packager),
                "--target",
                "all",
                "--stage-only",
                "--require-binaries",
                "--version",
                "2026.12.4",
                "--source-root",
                str(src),
                "--output-dir",
                str(out_dir),
            ],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr

    sums1 = _assert_valid_checksums_file(out1, out1 / "SHA256SUMS.txt")
    sums2 = _assert_valid_checksums_file(out2, out2 / "SHA256SUMS.txt")
    assert sums1 == sums2
    assert set(sums1) == {
        "release-manifest.json",
        "seraph-2026.12.4-linux.tar.gz",
        "seraph.rb",
    }

    tar_path = out1 / "seraph-2026.12.4-linux.tar.gz"
    # Verify gzip header embeds mtime=0 and empty filename for bit-for-bit reproducibility.
    raw_gz = tar_path.read_bytes()
    assert raw_gz[:2] == b"\x1f\x8b"
    assert (raw_gz[3] & 0x08) == 0  # RFC 1952 FNAME flag unset (empty filename)
    assert int.from_bytes(raw_gz[4:8], "little") == 0
    with gzip.GzipFile(fileobj=None, filename=str(tar_path), mode="rb") as gz:
        assert gz.read(1)  # readable stream

    with tarfile.open(tar_path, "r:gz") as tf:
        members = tf.getmembers()
        names = [m.name for m in members]
        assert names[0] == "seraph-2026.12.4"
        assert names[1:] == sorted(names[1:])
        by_name = {m.name: m for m in members}
        assert by_name["seraph-2026.12.4/backend/src/pkg/__init__.py"].mode == 0o644
        assert by_name["seraph-2026.12.4/backend/src/pkg/run.sh"].mode == 0o755
        assert by_name["seraph-2026.12.4/scripts/install_local.sh"].mode == 0o755
        assert all(
            m.uid == 0 and m.gid == 0 and m.uname == "root" and m.gname == "root" and m.mtime == 0
            for m in members
        )

    # Zero DMG created under --stage-only, but macos-dmg-stage is populated.
    assert not list(out1.glob("*.dmg"))
    assert (out1 / "macos-dmg-stage" / "Seraph-2026.12.4" / "release-manifest.json").is_file()


def test_package_release_homebrew_standalone_target_and_manifest_truth(tmp_path: Path) -> None:
    packager = tmp_path / "package_release.py"
    shutil.copyfile(PACKAGER_SRC, packager)
    src = _make_source_tree(tmp_path, include_rust_binaries=False, include_pixel_ui_dist=True)

    out_dir = tmp_path / "brew-out"
    res = subprocess.run(
        [
            sys.executable,
            str(packager),
            "--target",
            "homebrew-formula",
            "--stage-only",
            "--version",
            "1.0.0",
            "--download-url-base",
            "https://downloads.example.invalid/seraph/",
            "--source-root",
            str(src),
            "--output-dir",
            str(out_dir),
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr

    bundle = out_dir / "seraph-1.0.0-bundle.tar.gz"
    assert bundle.is_file()
    sums = _assert_valid_checksums_file(out_dir, out_dir / "SHA256SUMS.txt")
    assert set(sums) == {"release-manifest.json", "seraph-1.0.0-bundle.tar.gz", "seraph.rb"}

    formula = (out_dir / "seraph.rb").read_text(encoding="utf-8")
    assert 'url "https://downloads.example.invalid/seraph/v1.0.0/seraph-1.0.0-bundle.tar.gz"' in formula
    assert f'sha256 "{_sha256_file(bundle)}"' in formula
    assert 'depends_on "node"' in formula

    manifest = json.loads((out_dir / "release-manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == "seraph.release-manifest.v1"
    assert manifest["components"]["pixel_ui_dist"] == "bundled"
    assert manifest["components"]["frontend_dist"] == "absent_in_stage"
    assert manifest["rust_binaries"]["bundled"] == []
    assert manifest["rust_binaries"]["missing"] == list(_RUST_BINARY_NAMES)


def test_package_release_refuses_and_excludes_symlinks(tmp_path: Path) -> None:
    packager = tmp_path / "package_release.py"
    shutil.copyfile(PACKAGER_SRC, packager)

    outside_secret = tmp_path / "outside-secret.txt"
    outside_secret.write_text("TOP_SECRET_OUTSIDE_FILE\n", encoding="utf-8")
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (outside_dir / "leak.py").write_text("LEAK = True\n", encoding="utf-8")

    # 1. Symlinked required single file MUST fail closed.
    src_sym_req = _make_source_tree(tmp_path / "sym-req")
    req_file = src_sym_req / "env.dev.example"
    req_file.unlink()
    req_file.symlink_to(outside_secret)
    r_req = subprocess.run(
        [
            sys.executable,
            str(packager),
            "--target",
            "linux-bundle",
            "--stage-only",
            "--source-root",
            str(src_sym_req),
            "--output-dir",
            str(tmp_path / "out-sym-req"),
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_req.returncode == 1
    assert "symlinked" in r_req.stderr.lower()

    # 2. Symlinked file and directory inside source tree MUST be excluded and never dereferenced.
    src_sym_tree = _make_source_tree(tmp_path / "sym-tree")
    (src_sym_tree / "backend" / "src" / "sneaky_file.py").symlink_to(outside_secret)
    (src_sym_tree / "backend" / "src" / "sneaky_dir").symlink_to(outside_dir)
    out_sym_tree = tmp_path / "out-sym-tree"
    r_tree = subprocess.run(
        [
            sys.executable,
            str(packager),
            "--target",
            "linux-bundle",
            "--stage-only",
            "--version",
            "0.2.0",
            "--source-root",
            str(src_sym_tree),
            "--output-dir",
            str(out_sym_tree),
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_tree.returncode == 0, r_tree.stderr
    with tarfile.open(out_sym_tree / "seraph-0.2.0-linux.tar.gz", "r:gz") as tf:
        names = tf.getnames()
        assert not any("sneaky_file" in n or "sneaky_dir" in n or "leak.py" in n for n in names)
        assert not any(m.issym() or m.islnk() for m in tf.getmembers())

    # 3. Symlinked Rust binary MUST be treated as missing (rejected under --require-binaries).
    src_sym_bin = _make_source_tree(tmp_path / "sym-bin", include_rust_binaries=True)
    daemon_bin = src_sym_bin / "seraph-rs" / "target" / "release" / "seraph-daemon"
    daemon_bin.unlink()
    daemon_bin.symlink_to(outside_secret)
    r_bin = subprocess.run(
        [
            sys.executable,
            str(packager),
            "--target",
            "linux-bundle",
            "--stage-only",
            "--require-binaries",
            "--source-root",
            str(src_sym_bin),
            "--output-dir",
            str(tmp_path / "out-sym-bin"),
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_bin.returncode == 1
    assert "seraph-daemon" in r_bin.stderr

    # 4. Direct symlink inside build_reproducible_tar_gz input dir MUST be skipped.
    pkg_mod = _load_packager_module(packager)
    try:
        stage_dir = tmp_path / "direct-tar-src"
        stage_dir.mkdir()
        (stage_dir / "real.txt").write_text("ok\n", encoding="utf-8")
        (stage_dir / "link.txt").symlink_to(outside_secret)
        direct_tar = tmp_path / "direct.tar.gz"
        pkg_mod.build_reproducible_tar_gz(stage_dir, direct_tar, arc_prefix="seraph-direct")
        with tarfile.open(direct_tar, "r:gz") as tf:
            assert "seraph-direct/real.txt" in tf.getnames()
            assert "seraph-direct/link.txt" not in tf.getnames()
    finally:
        sys.modules.pop(pkg_mod.__name__, None)


def test_package_release_validation_checksum_dedup_and_non_darwin_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packager = tmp_path / "package_release.py"
    shutil.copyfile(PACKAGER_SRC, packager)
    pkg_mod = _load_packager_module(packager)
    try:
        for bad_version in ("", "../1.0", ".leading", "1.0;id", "a" * 65):
            with pytest.raises(ValueError, match="Invalid --version"):
                pkg_mod._validate_version(bad_version)

        for bad_url in (
            "http://example.com/rel",
            "https://user:pass@example.com/rel",
            "https://example.com/rel?token=1",
            "https://example.com/rel#frag",
            "https://example.com/has space",
        ):
            with pytest.raises(ValueError, match="Invalid HTTPS"):
                pkg_mod._validate_download_url_base(bad_url)

        with pytest.raises(ValueError, match="64 lowercase hex"):
            pkg_mod.render_homebrew_formula(
                version="1.0.0",
                tarball_name="seraph.tar.gz",
                tarball_sha256="ABCDEF",
                download_url_base="https://example.com",
            )
        with pytest.raises(ValueError, match="Control characters"):
            pkg_mod._ruby_string_escape("bad\nvalue")

        # write_checksums_manifest deduplicates, sorts, and skips dirs/missing paths.
        out = tmp_path / "sums-out"
        (out / "sub").mkdir(parents=True)
        file_z = out / "z.txt"
        file_a = out / "sub" / "a.txt"
        file_z.write_text("z", encoding="utf-8")
        file_a.write_text("a", encoding="utf-8")
        sums_path = pkg_mod.write_checksums_manifest(
            out,
            [file_z, file_a, file_z, out / "sub", out / "missing.txt"],
        )
        entries = _assert_valid_checksums_file(out, sums_path)
        assert list(entries.keys()) == ["sub/a.txt", "z.txt"]

        empty_out = tmp_path / "empty-sums"
        empty_out.mkdir()
        assert pkg_mod.write_checksums_manifest(empty_out, []).read_text(encoding="utf-8") == ""

        # Non-macOS macos-dmg without --stage-only fails closed without invoking hdiutil.
        def _forbid_subprocess(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("hdiutil must not be invoked")

        src = _make_source_tree(tmp_path / "guard-src")
        monkeypatch.setattr(pkg_mod.sys, "platform", "linux")
        monkeypatch.setattr(pkg_mod.subprocess, "run", _forbid_subprocess)
        cfg = pkg_mod.ReleaseConfig(
            target=pkg_mod.ReleaseTarget.MACOS_DMG,
            output_dir=tmp_path / "guard-out",
            version="0.1.0",
            stage_only=False,
            require_binaries=False,
            source_root=src,
            download_url_base="https://example.com",
        )
        with pytest.raises(RuntimeError, match="requires macOS /usr/bin/hdiutil"):
            pkg_mod.package_release(cfg)
    finally:
        sys.modules.pop(pkg_mod.__name__, None)


# ---------------------------------------------------------------------------
# 2. install_local.sh: syntax, symlink refusals, backup, .env preservation
# ---------------------------------------------------------------------------


def test_install_local_sh_bash_syntax_and_cli_validation(tmp_path: Path) -> None:
    repo, installer, workspace, env_file, _venv_dir, uv_log, child_env = _stage_installer_env(tmp_path)

    # Syntax check on the staged copy.
    syntax = subprocess.run(
        ["bash", "-n", str(installer)],
        cwd=str(tmp_path),
        env=child_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    # --help exits 0 and performs zero mutations.
    help_res = _run_installer(installer, ["--help"], cwd=tmp_path, env=child_env)
    assert help_res.returncode == 0
    assert "Usage:" in help_res.stdout
    assert not workspace.exists()
    assert not env_file.exists()
    assert not uv_log.exists()

    # Conflicting modes, unknown flag, missing arg, and broken repo layout fail closed.
    for bad_args, expected in (
        (["--install", "--upgrade", "--repo-dir", str(repo)], "conflicting mode"),
        (["--upgrade", "--uninstall", "--repo-dir", str(repo)], "conflicting mode"),
        (["--unknown-flag"], "unknown option"),
        (["--repo-dir"], "requires a path"),
    ):
        res = _run_installer(installer, bad_args, cwd=tmp_path, env=child_env)
        assert res.returncode != 0
        assert expected in res.stderr.lower()

    (repo / "backend" / "uv.lock").unlink()
    missing_lock = _run_installer(
        installer,
        ["--install", "--dry-run", "--repo-dir", str(repo)],
        cwd=tmp_path,
        env=child_env,
    )
    assert missing_lock.returncode != 0
    assert "uv.lock" in missing_lock.stderr


def test_install_local_sh_symlink_refusals(tmp_path: Path) -> None:
    repo, installer, workspace, _env_file, _venv_dir, uv_log, child_env = _stage_installer_env(tmp_path)

    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    outside_env = tmp_path / "outside.env"
    outside_env.write_text("SECRET=KEEP\n", encoding="utf-8")

    # 1. Symlinked workspace dir.
    sym_ws = tmp_path / "sym-ws"
    sym_ws.symlink_to(outside_dir)
    for mode in ("--install", "--upgrade"):
        res = _run_installer(
            installer,
            [mode, "--repo-dir", str(repo), "--workspace-dir", str(sym_ws)],
            cwd=tmp_path,
            env=child_env,
        )
        assert res.returncode != 0
        assert "symlink" in res.stderr.lower()

    # 2. Symlinked env file (live AND dangling) and symlinked env parent directory.
    live_sym_env = tmp_path / "live-sym.env"
    live_sym_env.symlink_to(outside_env)
    dangling_sym_env = tmp_path / "dangling-sym.env"
    dangling_sym_env.symlink_to(tmp_path / "does-not-exist.env")
    sym_env_parent = tmp_path / "sym-env-parent"
    sym_env_parent.symlink_to(outside_dir)
    for bad_env in (live_sym_env, dangling_sym_env, sym_env_parent / ".env.dev"):
        res = _run_installer(
            installer,
            [
                "--install",
                "--yes-overwrite-env",
                "--repo-dir",
                str(repo),
                "--workspace-dir",
                str(workspace),
                "--env-file",
                str(bad_env),
            ],
            cwd=tmp_path,
            env=child_env,
        )
        assert res.returncode != 0
        assert "symlink" in res.stderr.lower()
    assert outside_env.read_text(encoding="utf-8") == "SECRET=KEEP\n"

    # 3. Symlinked venv dir and symlinked venv parent directory.
    sym_venv = tmp_path / "sym-venv"
    sym_venv.symlink_to(outside_dir)
    sym_venv_parent = tmp_path / "sym-venv-parent"
    sym_venv_parent.symlink_to(outside_dir)
    valid_env = tmp_path / "valid-env" / ".env.dev"
    for bad_venv in (sym_venv, sym_venv_parent / "venv"):
        res = _run_installer(
            installer,
            [
                "--install",
                "--dry-run",
                "--repo-dir",
                str(repo),
                "--workspace-dir",
                str(workspace),
                "--env-file",
                str(valid_env),
                "--venv-dir",
                str(bad_venv),
            ],
            cwd=tmp_path,
            env=child_env,
        )
        assert res.returncode != 0
        assert "symlink" in res.stderr.lower()

    # 4. Symlinked backups/ dir inside workspace MUST be refused on --upgrade.
    ws_with_sym_backups = tmp_path / "ws-sym-backups"
    ws_with_sym_backups.mkdir()
    (ws_with_sym_backups / "backups").symlink_to(outside_dir)
    r_backups = _run_installer(
        installer,
        [
            "--upgrade",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(ws_with_sym_backups),
            "--env-file",
            str(valid_env),
        ],
        cwd=tmp_path,
        env=child_env,
    )
    assert r_backups.returncode != 0
    assert "symlink" in r_backups.stderr.lower()

    assert not uv_log.exists()


def test_install_local_sh_env_creation_dry_run_backup_depth2_and_uninstall_safety(
    tmp_path: Path,
) -> None:
    repo, installer, workspace, env_file, venv_dir, uv_log, child_env = _stage_installer_env(tmp_path)

    # 1. Fresh --install creates env atomically from template with mode 0600 and workspace 0700.
    r_init = _run_installer(
        installer,
        [
            "--install",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(env_file),
            "--venv-dir",
            str(venv_dir),
        ],
        cwd=tmp_path,
        env=child_env,
    )
    assert r_init.returncode == 0, r_init.stderr
    assert (workspace.stat().st_mode & 0o777) == 0o700
    assert (env_file.stat().st_mode & 0o777) == 0o600
    assert env_file.read_bytes() == ENV_TEMPLATE_SRC.read_bytes()

    # 2. Customize env; --dry-run --yes-overwrite-env must NOT overwrite it.
    sentinel = "SERAPH_HYGIENE_SENTINEL_918273"
    env_file.write_text(f"CUSTOM_KEY={sentinel}\n", encoding="utf-8")
    os.chmod(env_file, 0o600)
    r_dry = _run_installer(
        installer,
        [
            "--install",
            "--dry-run",
            "--yes-overwrite-env",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(env_file),
        ],
        cwd=tmp_path,
        env=child_env,
    )
    assert r_dry.returncode == 0, r_dry.stderr
    assert "would overwrite existing env file" in r_dry.stdout
    assert sentinel in env_file.read_text(encoding="utf-8")
    assert sentinel not in r_dry.stdout and sentinel not in r_dry.stderr

    # 3. --upgrade --dry-run creates no backups/.
    r_up_dry = _run_installer(
        installer,
        [
            "--upgrade",
            "--dry-run",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(env_file),
        ],
        cwd=tmp_path,
        env=child_env,
    )
    assert r_up_dry.returncode == 0, r_up_dry.stderr
    assert not (workspace / "backups").exists()

    # 4. Populate depth-2 SQLite DB, canonical metadata, AND symlinked decoys pointing outside.
    sub_dir = workspace / "nested"
    sub_dir.mkdir()
    nested_db = sub_dir / "state.sqlite3"
    conn = sqlite3.connect(str(nested_db))
    try:
        conn.execute("CREATE TABLE items (k TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO items (k) VALUES ('nested-row')")
        conn.commit()
    finally:
        conn.close()
    (workspace / "own-server-endpoint.json").write_text('{"host":"127.0.0.1"}\n', encoding="utf-8")
    (workspace / "composition.patch.json").write_text("{}\n", encoding="utf-8")

    outside_db = tmp_path / "outside.db"
    outside_conn = sqlite3.connect(str(outside_db))
    try:
        outside_conn.execute("CREATE TABLE secrets (s TEXT)")
        outside_conn.execute("INSERT INTO secrets (s) VALUES ('must-not-copy')")
        outside_conn.commit()
    finally:
        outside_conn.close()
    (workspace / "decoy.db").symlink_to(outside_db)
    outside_meta = tmp_path / "outside-meta.json"
    outside_meta.write_text('{"leak":true}\n', encoding="utf-8")
    (workspace / "starter-packs.json").symlink_to(outside_meta)

    # Seed a depth-2 SQLite file under backups/ to verify backups/ itself is never backed up recursively.
    (workspace / "backups").mkdir()
    existing_backup_db = workspace / "backups" / "existing.sqlite3"
    eb_conn = sqlite3.connect(str(existing_backup_db))
    try:
        eb_conn.execute("CREATE TABLE old_backup (id INTEGER PRIMARY KEY)")
        eb_conn.commit()
    finally:
        eb_conn.close()

    r_up1 = _run_installer(
        installer,
        [
            "--upgrade",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(env_file),
            "--venv-dir",
            str(venv_dir),
        ],
        cwd=tmp_path,
        env=child_env,
    )
    assert r_up1.returncode == 0, r_up1.stderr
    backups = sorted((workspace / "backups").glob("pre-upgrade-*"))
    assert len(backups) == 1
    bdir = backups[0]
    assert (bdir.stat().st_mode & 0o777) == 0o700
    assert ((bdir / "backup-manifest.txt").stat().st_mode & 0o777) == 0o600
    manifest_text = (bdir / "backup-manifest.txt").read_text(encoding="utf-8")
    assert "seraph_backup_schema=1" in manifest_text
    assert "backed_up=nested/state.sqlite3" in manifest_text
    assert "backed_up=own-server-endpoint.json" in manifest_text
    assert "backed_up=composition.patch.json" in manifest_text
    assert "backed_up_count=3" in manifest_text
    assert "existing.sqlite3" not in manifest_text
    assert not (bdir / "backups" / "existing.sqlite3").exists()
    assert not (bdir / "decoy.db").exists()
    assert not (bdir / "starter-packs.json").exists()
    assert ((bdir / "nested" / "state.sqlite3").stat().st_mode & 0o777) == 0o600
    assert ((bdir / "own-server-endpoint.json").stat().st_mode & 0o777) == 0o600

    bconn = sqlite3.connect(str(bdir / "nested" / "state.sqlite3"))
    try:
        assert bconn.execute("SELECT k FROM items").fetchall() == [("nested-row",)]
    finally:
        bconn.close()
    assert sentinel in env_file.read_text(encoding="utf-8")
    assert sentinel not in r_up1.stdout and sentinel not in r_up1.stderr

    # 5. --uninstall removes real managed dirs, preserves workspace/backups/env, skips symlinked pids.
    outside_pids = tmp_path / "outside-pids"
    outside_pids.mkdir()
    (outside_pids / "keep.pid").write_text("123\n", encoding="utf-8")
    (repo / "pids").symlink_to(outside_pids)
    (repo / "logs").mkdir()
    (repo / "logs" / "app.log").write_text("log\n", encoding="utf-8")
    venv_dir.mkdir(parents=True)
    (venv_dir / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")

    r_un = _run_installer(
        installer,
        [
            "--uninstall",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(env_file),
            "--venv-dir",
            str(venv_dir),
        ],
        cwd=tmp_path,
        env=child_env,
    )
    assert r_un.returncode == 0, r_un.stderr
    assert not venv_dir.exists()
    assert not (repo / "logs").exists()
    assert (outside_pids / "keep.pid").is_file()
    assert nested_db.is_file()
    assert bdir.is_dir()
    assert sentinel in env_file.read_text(encoding="utf-8")
    assert uv_log.is_file()


# ---------------------------------------------------------------------------
# 3. .github/workflows/pr-size-advisory.yml: policy + embedded script execution
# ---------------------------------------------------------------------------


def _extract_pr_size_python_script(workflow_doc: dict[str, object]) -> str:
    jobs = workflow_doc["jobs"]
    assert isinstance(jobs, dict)
    pr_size_job = jobs["pr-size"]
    assert isinstance(pr_size_job, dict)
    steps = pr_size_job["steps"]
    assert isinstance(steps, list)
    measure_step = steps[1]
    assert isinstance(measure_step, dict)
    run_text = measure_step["run"]
    assert isinstance(run_text, str)
    marker = "python3 - <<'PY'\n"
    start = run_text.index(marker) + len(marker)
    end = run_text.rindex("\nPY")
    return run_text[start:end]


def test_pr_size_advisory_workflow_contract_and_diff_logic(tmp_path: Path) -> None:
    doc = yaml.safe_load(PR_SIZE_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)

    # PyYAML parses bare `on` as boolean True in YAML 1.1.
    triggers = doc.get("on") or doc.get(True)
    assert isinstance(triggers, dict)
    pr_trigger = triggers["pull_request"]
    assert set(pr_trigger["types"]) == {"opened", "synchronize", "reopened"}
    assert set(pr_trigger["branches"]) == {"develop", "main"}
    assert doc["permissions"] == {"contents": "read"}

    steps = doc["jobs"]["pr-size"]["steps"]
    uses_refs = [step["uses"] for step in steps if "uses" in step]
    assert uses_refs == ["actions/checkout@v4"]
    run_script = steps[1]["run"]
    assert "${{" not in run_script, "Workflow expressions must pass via env:, not inline in run:"

    # Execute the exact embedded Python counter against a local temporary git repository.
    script_path = tmp_path / "pr_size.py"
    script_path.write_text(_extract_pr_size_python_script(doc), encoding="utf-8")

    git_repo = tmp_path / "git-repo"
    git_repo.mkdir()
    git_env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin",
        "HOME": str(tmp_path),
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
        "LC_ALL": "C",
    }

    def git(*args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=str(git_repo),
            env=git_env,
            check=True,
            capture_output=True,
            text=True,
        )

    def run_counter(summary_file: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script_path)],
            cwd=str(git_repo),
            env={
                **git_env,
                "BASE_REF": "develop",
                "MAX_NET_ADDITIONS": "1500",
                "GITHUB_STEP_SUMMARY": str(summary_file),
            },
            capture_output=True,
            text=True,
            check=False,
        )

    git("init", "-b", "develop")
    (git_repo / "legacy.py").write_text(
        "".join(f"old_{i} = {i}\n" for i in range(1800)),
        encoding="utf-8",
    )
    (git_repo / "keep.py").write_text("a = 1\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")
    git("update-ref", "refs/remotes/origin/develop", "HEAD")

    # Case A: large deletion cleanup PR (+100 / -1800 => -1700 net) + huge lockfile + binary.
    git("checkout", "-b", "cleanup")
    (git_repo / "legacy.py").unlink()
    (git_repo / "clean.py").write_text(
        "".join(f"new_{i} = {i}\n" for i in range(100)),
        encoding="utf-8",
    )
    (git_repo / "uv.lock").write_text(
        "".join(f"lock_{i} = {i}\n" for i in range(2500)),
        encoding="utf-8",
    )
    (git_repo / "asset.bin").write_bytes(b"\x00\x01\x02\xff" * 64)
    git("add", "-A")
    git("commit", "-m", "cleanup")

    cleanup_summary = tmp_path / "cleanup-summary.md"
    r_cleanup = run_counter(cleanup_summary)
    assert r_cleanup.returncode == 0, r_cleanup.stderr
    assert "::warning" not in r_cleanup.stdout
    cleanup_text = cleanup_summary.read_text(encoding="utf-8")
    assert "**Insertions:** +100 LOC" in cleanup_text
    assert "**Deletions:** -1800 LOC" in cleanup_text
    assert "**Net additions:** -1700 LOC" in cleanup_text
    assert "**Excluded lockfiles:** 1" in cleanup_text
    assert "**Excluded binaries:** 1" in cleanup_text
    assert "Within advisory threshold" in cleanup_text

    # Case B: large net addition PR (+1601 / 0) emits ::warning:: and STILL exits 0.
    git("checkout", "-b", "large-feature", "develop")
    (git_repo / "big.py").write_text(
        "".join(f"line_{i} = {i}\n" for i in range(1601)),
        encoding="utf-8",
    )
    (git_repo / "nested").mkdir()
    (git_repo / "nested" / "package-lock.json").write_text("{\n}\n", encoding="utf-8")
    (git_repo / "Cargo.lock").write_text("version = 3\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-m", "large feature")

    large_summary = tmp_path / "large-summary.md"
    r_large = run_counter(large_summary)
    assert r_large.returncode == 0, r_large.stderr
    assert "::warning title=PR size advisory::" in r_large.stdout
    assert "Net additions (1601 LOC: +1601/-0)" in r_large.stdout
    large_text = large_summary.read_text(encoding="utf-8")
    assert "**Excluded lockfiles:** 2" in large_text
    assert "ADVISORY: Net additions (+1601 LOC) exceed threshold (1500 LOC)." in large_text

    # Case C: exact 1500 boundary (+1500 / 0) MUST NOT emit ::warning::.
    git("checkout", "-b", "exact-boundary", "develop")
    (git_repo / "exact.py").write_text(
        "".join(f"exact_{i} = {i}\n" for i in range(1500)),
        encoding="utf-8",
    )
    git("add", "-A")
    git("commit", "-m", "exact boundary")

    exact_summary = tmp_path / "exact-summary.md"
    r_exact = run_counter(exact_summary)
    assert r_exact.returncode == 0, r_exact.stderr
    assert "::warning" not in r_exact.stdout
    exact_text = exact_summary.read_text(encoding="utf-8")
    assert "**Net additions:** +1500 LOC" in exact_text
    assert "Within advisory threshold (+1500 LOC <= 1500 LOC)." in exact_text

    # Case D: rename non-lockfile -> uv.lock with additions MUST be counted, while
    # pure lockfile -> lockfile rename is excluded. Also verify filename sanitization
    # and the 50-entry summary cap.
    base_notes = "".join(f"line_{i}\n" for i in range(50))
    git("checkout", "-b", "rename-base", "develop")
    (git_repo / "notes.txt").write_text(base_notes, encoding="utf-8")
    (git_repo / "Cargo.lock").write_text("version = 3\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-m", "rename base")
    git("update-ref", "refs/remotes/origin/develop", "HEAD")

    git("checkout", "-b", "rename-pr", "rename-base")
    git("mv", "notes.txt", "uv.lock")
    (git_repo / "uv.lock").write_text(
        base_notes + "".join(f"smuggled_{i} = {i}\n" for i in range(20)),
        encoding="utf-8",
    )
    (git_repo / "moved").mkdir()
    git("mv", "Cargo.lock", "moved/Cargo.lock")
    (git_repo / "00_evil`name.bin").write_bytes(b"\x00\x01\x02\x03")
    for idx in range(50):
        (git_repo / f"bin_{idx:02d}.bin").write_bytes(b"\x00\x01")
    git("add", "-A")
    git("commit", "-m", "rename test")

    rename_summary = tmp_path / "rename-summary.md"
    r_rename = run_counter(rename_summary)
    assert r_rename.returncode == 0, r_rename.stderr
    rename_text = rename_summary.read_text(encoding="utf-8")
    assert "**Counted files:** 1" in rename_text
    assert "**Insertions:** +20 LOC" in rename_text
    assert "**Net additions:** +20 LOC" in rename_text
    assert "**Excluded lockfiles:** 1" in rename_text
    assert "**Excluded binaries:** 51" in rename_text
    assert "00_evil\\u0060name.bin" in rename_text
    assert "- ... (+1 more)" in rename_text
