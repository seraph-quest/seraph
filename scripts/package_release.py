#!/usr/bin/env python3
"""Cross-platform deterministic release packager for Seraph (#1323).

Supports staging and packaging:
- ``macos-dmg``: stages macOS bundle and invokes ``/usr/bin/hdiutil create``
  only when running on macOS without ``--stage-only``.
- ``linux-bundle``: produces a bit-for-bit reproducible ``.tar.gz`` archive
  (sorted entries, normalized permissions, zero timestamps/user leaks) plus an
  AppImage ``Seraph.AppDir`` with executable ``AppRun`` wrapper passing writable
  XDG data/config/venv paths.
- ``homebrew-formula``: renders a valid, properly escaped ``seraph.rb`` formula
  pinned to the real computed SHA-256 of the packaged release tarball and
  passing writable XDG data/config/venv paths so read-only Homebrew Cellar
  installations work cleanly.
- ``all``: runs all three targets and writes a deterministic ``SHA256SUMS.txt``.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from enum import StrEnum
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
from urllib.parse import urlsplit

_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$")
_RUST_BINARIES: tuple[str, ...] = (
    "seraph-daemon",
    "seraph-mcp-host",
    "seraph-mcp-serve",
)
_EXCLUDED_DIR_NAMES: frozenset[str] = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".git",
        "node_modules",
        ".venv",
        "docker-data",
        ".agent-evidence",
        ".agent-worktrees",
    }
)
_EXCLUDED_FILE_SUFFIXES: tuple[str, ...] = (
    ".env",
    ".pyc",
    ".pyo",
    ".db",
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".sqlite",
    ".sqlite-wal",
    ".sqlite-shm",
    ".sqlite-journal",
    ".sqlite3",
    ".sqlite3-wal",
    ".sqlite3-shm",
    ".sqlite3-journal",
    ".key",
    ".pem",
    ".p12",
    ".pfx",
)
_EXCLUDED_EXACT_NAMES: frozenset[str] = frozenset(
    {
        ".ds_store",
        ".env",
        ".env.dev",
        ".env.prod",
        ".env.local",
        ".envrc",
        "vault.key",
    }
)
_DEFAULT_DOWNLOAD_URL_BASE = "https://github.com/seraph-quest/seraph/releases/download"


class ReleaseTarget(StrEnum):
    MACOS_DMG = "macos-dmg"
    LINUX_BUNDLE = "linux-bundle"
    HOMEBREW_FORMULA = "homebrew-formula"
    ALL = "all"


@dataclass(frozen=True)
class ReleaseConfig:
    target: ReleaseTarget
    output_dir: Path
    version: str
    stage_only: bool
    require_binaries: bool
    source_root: Path
    download_url_base: str


@dataclass(frozen=True)
class StagingSummary:
    staging_dir: Path
    manifest_path: Path
    bundled_binaries: tuple[str, ...]
    missing_binaries: tuple[str, ...]
    frontend_dist_bundled: bool
    pixel_ui_dist_bundled: bool


@dataclass(frozen=True)
class PackageResult:
    staging: StagingSummary
    artifacts: tuple[Path, ...]
    checksums_path: Path
    homebrew_formula_path: Path | None = None
    linux_tarball_path: Path | None = None
    appdir_path: Path | None = None
    macos_dmg_path: Path | None = None


def _validate_version(version: str) -> str:
    if not _VERSION_RE.fullmatch(version):
        raise ValueError(
            f"Invalid --version {version!r}: must match ^[0-9A-Za-z][0-9A-Za-z._+-]{{0,63}}$"
        )
    return version


def _validate_download_url_base(raw_url: str) -> str:
    cleaned = raw_url.strip().rstrip("/")
    parsed = urlsplit(cleaned)
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in cleaned)
    ):
        raise ValueError(f"Invalid HTTPS --download-url-base: {raw_url!r}")
    return cleaned


def _is_excluded_path(name: str) -> bool:
    lowered = name.lower()
    if lowered in _EXCLUDED_EXACT_NAMES or lowered in _EXCLUDED_DIR_NAMES:
        return True
    if lowered.startswith(".env."):
        return True
    return lowered.endswith(_EXCLUDED_FILE_SUFFIXES)


def _copy_tree_filtered(src: Path, dst: Path) -> int:
    """Copy a source tree deterministically while excluding caches, secrets, and symlinks."""
    copied = 0
    for root, dirs, files in os.walk(src, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not _is_excluded_path(d))
        rel_root = Path(root).relative_to(src)
        target_root = dst / rel_root
        target_root.mkdir(parents=True, exist_ok=True)
        for filename in sorted(files):
            if _is_excluded_path(filename):
                continue
            src_file = Path(root) / filename
            if src_file.is_symlink() or not src_file.is_file():
                continue
            dst_file = target_root / filename
            shutil.copyfile(src_file, dst_file)
            src_mode = src_file.stat().st_mode
            dst_mode = 0o755 if (src_mode & stat.S_IXUSR) else 0o644
            os.chmod(dst_file, dst_mode)
            copied += 1
    return copied


def _copy_single_file(src: Path, dst: Path, *, mode: int) -> None:
    if src.is_symlink() or not src.is_file():
        raise FileNotFoundError(f"Required release file missing or symlinked: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    os.chmod(dst, mode)


def sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65_536)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def stage_release_tree(config: ReleaseConfig) -> StagingSummary:
    """Assemble the deterministic staged release directory."""
    src = config.source_root.resolve()
    staging_dir = config.output_dir / "staging" / f"seraph-{config.version}"
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)

    # Required Python backend files.
    backend_src = src / "backend" / "src"
    backend_cfg = src / "backend" / "config"
    if not backend_src.is_dir() or not backend_cfg.is_dir():
        raise FileNotFoundError(f"Missing backend/src or backend/config under {src}")
    _copy_tree_filtered(backend_src, staging_dir / "backend" / "src")
    _copy_tree_filtered(backend_cfg, staging_dir / "backend" / "config")
    _copy_single_file(
        src / "backend" / "pyproject.toml",
        staging_dir / "backend" / "pyproject.toml",
        mode=0o644,
    )
    _copy_single_file(
        src / "backend" / "uv.lock",
        staging_dir / "backend" / "uv.lock",
        mode=0o644,
    )

    # Installer and non-secret env template.
    _copy_single_file(
        src / "scripts" / "install_local.sh",
        staging_dir / "scripts" / "install_local.sh",
        mode=0o755,
    )
    _copy_single_file(
        src / "env.dev.example",
        staging_dir / "env.dev.example",
        mode=0o644,
    )

    # Optional prebuilt frontend & @seraph/pixel-ui bundles.
    frontend_dist_src = src / "frontend" / "dist"
    frontend_dist_bundled = False
    if frontend_dist_src.is_dir() and not frontend_dist_src.is_symlink():
        frontend_dist_bundled = _copy_tree_filtered(frontend_dist_src, staging_dir / "frontend" / "dist") > 0

    pixel_ui_dist_src = src / "packages" / "pixel-ui" / "dist"
    pixel_ui_dist_bundled = False
    if pixel_ui_dist_src.is_dir() and not pixel_ui_dist_src.is_symlink():
        pixel_ui_dist_bundled = (
            _copy_tree_filtered(pixel_ui_dist_src, staging_dir / "packages" / "pixel-ui" / "dist") > 0
        )

    # Optional/required native Rust binaries.
    rust_release_dir = src / "seraph-rs" / "target" / "release"
    bundled_binaries: list[str] = []
    missing_binaries: list[str] = []
    for binary_name in _RUST_BINARIES:
        candidate = rust_release_dir / binary_name
        if candidate.is_file() and not candidate.is_symlink():
            _copy_single_file(candidate, staging_dir / "bin" / binary_name, mode=0o755)
            bundled_binaries.append(binary_name)
        else:
            missing_binaries.append(binary_name)

    # Optional GUI binary (seraph-app) for Linux AppImage direct launch.
    gui_candidate = rust_release_dir / "seraph-app"
    if gui_candidate.is_file() and not gui_candidate.is_symlink():
        _copy_single_file(gui_candidate, staging_dir / "bin" / "seraph-app", mode=0o755)
        bundled_binaries.append("seraph-app")

    if config.require_binaries and missing_binaries:
        raise FileNotFoundError(
            f"Missing required Rust release binaries in {rust_release_dir}: {', '.join(missing_binaries)}"
        )

    manifest_payload = {
        "schema_version": "seraph.release-manifest.v1",
        "version": config.version,
        "target": config.target.value,
        "stage_only": config.stage_only,
        "components": {
            "backend": "bundled",
            "installer": "scripts/install_local.sh",
            "env_template": "env.dev.example",
            "frontend_dist": "bundled" if frontend_dist_bundled else "absent_in_stage",
            "pixel_ui_dist": "bundled" if pixel_ui_dist_bundled else "absent_in_stage",
        },
        "rust_binaries": {
            "bundled": bundled_binaries,
            "missing": missing_binaries,
        },
    }
    manifest_path = staging_dir / "release-manifest.json"
    manifest_path.write_text(
        json.dumps(manifest_payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.chmod(manifest_path, 0o644)

    return StagingSummary(
        staging_dir=staging_dir,
        manifest_path=manifest_path,
        bundled_binaries=tuple(bundled_binaries),
        missing_binaries=tuple(missing_binaries),
        frontend_dist_bundled=frontend_dist_bundled,
        pixel_ui_dist_bundled=pixel_ui_dist_bundled,
    )


def build_reproducible_tar_gz(source_dir: Path, archive_path: Path, *, arc_prefix: str) -> Path:
    """Create a deterministic ``.tar.gz`` with sorted entries, normalized modes, and zero mtime/ids."""
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    entries: list[Path] = []
    for root, dirs, files in os.walk(source_dir, followlinks=False):
        dirs[:] = sorted(dirs)
        root_path = Path(root)
        if root_path != source_dir:
            entries.append(root_path)
        for filename in sorted(files):
            entries.append(root_path / filename)
    entries.sort(key=lambda item: item.relative_to(source_dir).as_posix())

    with archive_path.open("wb") as raw_fh:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=0, compresslevel=9) as gz_fh:
            with tarfile.open(fileobj=gz_fh, mode="w", format=tarfile.GNU_FORMAT) as tar:
                root_info = tarfile.TarInfo(name=arc_prefix)
                root_info.type = tarfile.DIRTYPE
                root_info.mode = 0o755
                root_info.uid = 0
                root_info.gid = 0
                root_info.uname = "root"
                root_info.gname = "root"
                root_info.mtime = 0
                tar.addfile(root_info)

                for path in entries:
                    rel = path.relative_to(source_dir).as_posix()
                    arcname = f"{arc_prefix}/{rel}"
                    if path.is_symlink():
                        continue
                    info = tarfile.TarInfo(name=arcname)
                    info.uid = 0
                    info.gid = 0
                    info.uname = "root"
                    info.gname = "root"
                    info.mtime = 0
                    if path.is_dir():
                        info.type = tarfile.DIRTYPE
                        info.mode = 0o755
                        tar.addfile(info)
                    elif path.is_file():
                        st = path.stat()
                        info.type = tarfile.REGTYPE
                        info.size = st.st_size
                        info.mode = 0o755 if (st.st_mode & stat.S_IXUSR) else 0o644
                        with path.open("rb") as member_fh:
                            tar.addfile(info, fileobj=member_fh)
    os.chmod(archive_path, 0o644)
    return archive_path


def build_linux_appdir(staging_dir: Path, output_dir: Path, version: str) -> Path:
    """Create a clean Linux AppImage ``Seraph.AppDir`` with writable XDG ``AppRun`` defaults."""
    appdir = output_dir / "linux-appdir" / "Seraph.AppDir"
    if appdir.exists():
        shutil.rmtree(appdir)
    usr_share = appdir / "usr" / "share" / "seraph"
    _copy_tree_filtered(staging_dir, usr_share)

    apprun_path = appdir / "AppRun"
    apprun_script = """#!/usr/bin/env bash
set -euo pipefail
HERE="$(cd -- "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_ROOT="${HERE}/usr/share/seraph"
if [ -x "${APP_ROOT}/bin/seraph-app" ]; then
  exec "${APP_ROOT}/bin/seraph-app" "$@"
fi
DATA_HOME="${XDG_DATA_HOME:-${HOME}/.local/share}/seraph"
CONFIG_HOME="${XDG_CONFIG_HOME:-${HOME}/.config}/seraph"
exec "${APP_ROOT}/scripts/install_local.sh" \\
  --repo-dir "${APP_ROOT}" \\
  --workspace-dir "${DATA_HOME}/workspace" \\
  --venv-dir "${DATA_HOME}/venv" \\
  --env-file "${CONFIG_HOME}/.env.dev" \\
  "$@"
"""
    apprun_path.write_text(apprun_script, encoding="utf-8")
    os.chmod(apprun_path, 0o755)

    desktop_path = appdir / "seraph.desktop"
    desktop_content = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Seraph\n"
        f"X-AppImage-Version={version}\n"
        "Exec=AppRun\n"
        "Icon=seraph\n"
        "Categories=Utility;\n"
        "Terminal=false\n"
    )
    desktop_path.write_text(desktop_content, encoding="utf-8")
    os.chmod(desktop_path, 0o644)
    return appdir


def _ruby_string_escape(value: str) -> str:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"Control characters are forbidden in Ruby formula string: {value!r}")
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("#", "\\#")
    )


def render_homebrew_formula(
    *,
    version: str,
    tarball_name: str,
    tarball_sha256: str,
    download_url_base: str,
) -> str:
    """Render a valid, properly escaped Homebrew ``seraph.rb`` formula with writable XDG defaults."""
    if not re.fullmatch(r"[0-9a-f]{64}", tarball_sha256):
        raise ValueError("Homebrew formula sha256 must be 64 lowercase hex characters")
    url = f"{download_url_base}/v{version}/{tarball_name}"
    esc_url = _ruby_string_escape(url)
    esc_version = _ruby_string_escape(version)
    esc_sha = _ruby_string_escape(tarball_sha256)
    return (
        "class Seraph < Formula\n"
        '  desc "Local-first proactive guardian and operator cockpit"\n'
        '  homepage "https://github.com/seraph-quest/seraph"\n'
        f'  url "{esc_url}"\n'
        f'  version "{esc_version}"\n'
        f'  sha256 "{esc_sha}"\n'
        '  license "MIT"\n'
        "\n"
        '  depends_on "python@3.12"\n'
        '  depends_on "uv"\n'
        '  depends_on "node"\n'
        "\n"
        "  def install\n"
        '    libexec.install Dir["*"]\n'
        '    chmod 0755, libexec/"scripts/install_local.sh"\n'
        '    (bin/"seraph-install").write <<~EOS\n'
        "      #!/bin/bash\n"
        "      set -euo pipefail\n"
        '      DATA_HOME="${XDG_DATA_HOME:-${HOME}/.local/share}/seraph"\n'
        '      CONFIG_HOME="${XDG_CONFIG_HOME:-${HOME}/.config}/seraph"\n'
        '      exec "#{libexec}/scripts/install_local.sh" \\\n'
        '        --repo-dir "#{libexec}" \\\n'
        '        --workspace-dir "${DATA_HOME}/workspace" \\\n'
        '        --venv-dir "${DATA_HOME}/venv" \\\n'
        '        --env-file "${CONFIG_HOME}/.env.dev" \\\n'
        '        "$@"\n'
        "    EOS\n"
        '    chmod 0755, bin/"seraph-install"\n'
        "  end\n"
        "\n"
        "  test do\n"
        '    assert_match "Seraph local", shell_output("#{bin}/seraph-install --help")\n'
        "  end\n"
        "end\n"
    )


def write_checksums_manifest(output_dir: Path, artifact_paths: list[Path]) -> Path:
    """Write deterministic ``SHA256SUMS.txt`` sorted lexicographically by relative filename."""
    unique_sorted = sorted(
        {path.resolve() for path in artifact_paths if path.is_file()},
        key=lambda p: p.relative_to(output_dir.resolve()).as_posix(),
    )
    lines = [
        f"{sha256_file(path)}  {path.relative_to(output_dir.resolve()).as_posix()}"
        for path in unique_sorted
    ]
    checksums_path = output_dir / "SHA256SUMS.txt"
    checksums_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    os.chmod(checksums_path, 0o644)
    return checksums_path


def package_release(config: ReleaseConfig) -> PackageResult:
    """Run the selected release packaging target(s) deterministically."""
    config.output_dir.mkdir(parents=True, exist_ok=True)
    staging = stage_release_tree(config)
    artifacts: list[Path] = []
    # Copy top-level manifest into output_dir so SHA256SUMS covers it cleanly.
    top_manifest = config.output_dir / "release-manifest.json"
    shutil.copyfile(staging.manifest_path, top_manifest)
    os.chmod(top_manifest, 0o644)
    artifacts.append(top_manifest)

    linux_tarball: Path | None = None
    appdir_path: Path | None = None
    macos_dmg_path: Path | None = None
    homebrew_formula_path: Path | None = None

    want_linux = config.target in (ReleaseTarget.LINUX_BUNDLE, ReleaseTarget.ALL)
    want_macos = config.target in (ReleaseTarget.MACOS_DMG, ReleaseTarget.ALL)
    want_brew = config.target in (ReleaseTarget.HOMEBREW_FORMULA, ReleaseTarget.ALL)

    if want_linux:
        linux_tarball = build_reproducible_tar_gz(
            staging.staging_dir,
            config.output_dir / f"seraph-{config.version}-linux.tar.gz",
            arc_prefix=f"seraph-{config.version}",
        )
        artifacts.append(linux_tarball)
        appdir_path = build_linux_appdir(staging.staging_dir, config.output_dir, config.version)

    if want_macos:
        dmg_stage = config.output_dir / "macos-dmg-stage" / f"Seraph-{config.version}"
        if dmg_stage.exists():
            shutil.rmtree(dmg_stage)
        _copy_tree_filtered(staging.staging_dir, dmg_stage)
        if not config.stage_only:
            if sys.platform != "darwin":
                raise RuntimeError(
                    "macos-dmg packaging requires macOS /usr/bin/hdiutil (pass --stage-only on non-macOS hosts)"
                )
            dmg_out = config.output_dir / f"Seraph-{config.version}-macos.dmg"
            if dmg_out.exists():
                dmg_out.unlink()
            subprocess.run(
                [
                    "/usr/bin/hdiutil",
                    "create",
                    "-volname",
                    f"Seraph-{config.version}",
                    "-srcfolder",
                    str(dmg_stage),
                    "-ov",
                    "-format",
                    "UDZO",
                    str(dmg_out),
                ],
                check=True,
            )
            macos_dmg_path = dmg_out
            artifacts.append(dmg_out)

    if want_brew:
        formula_archive = linux_tarball
        if formula_archive is None:
            formula_archive = build_reproducible_tar_gz(
                staging.staging_dir,
                config.output_dir / f"seraph-{config.version}-bundle.tar.gz",
                arc_prefix=f"seraph-{config.version}",
            )
            artifacts.append(formula_archive)
        formula_sha = sha256_file(formula_archive)
        formula_text = render_homebrew_formula(
            version=config.version,
            tarball_name=formula_archive.name,
            tarball_sha256=formula_sha,
            download_url_base=config.download_url_base,
        )
        homebrew_formula_path = config.output_dir / "seraph.rb"
        homebrew_formula_path.write_text(formula_text, encoding="utf-8")
        os.chmod(homebrew_formula_path, 0o644)
        artifacts.append(homebrew_formula_path)

    checksums_path = write_checksums_manifest(config.output_dir, artifacts)
    return PackageResult(
        staging=staging,
        artifacts=tuple(artifacts),
        checksums_path=checksums_path,
        homebrew_formula_path=homebrew_formula_path,
        linux_tarball_path=linux_tarball,
        appdir_path=appdir_path,
        macos_dmg_path=macos_dmg_path,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Stage and package cross-platform Seraph releases deterministically.",
    )
    parser.add_argument(
        "--target",
        type=str,
        choices=[t.value for t in ReleaseTarget],
        default=ReleaseTarget.ALL.value,
        help="Packaging target (default: all)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Destination directory for staged files, archives, formula, and SHA256SUMS.txt",
    )
    parser.add_argument(
        "--version",
        type=str,
        default="0.1.0",
        help="Release version string (default: 0.1.0)",
    )
    parser.add_argument(
        "--stage-only",
        action="store_true",
        help="Stage release artifacts and manifests without invoking hdiutil",
    )
    parser.add_argument(
        "--require-binaries",
        action="store_true",
        help="Fail if native Rust binaries (seraph-daemon, seraph-mcp-host, seraph-mcp-serve) are absent",
    )
    parser.add_argument(
        "--source-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Seraph repository root (default: inferred from script location)",
    )
    parser.add_argument(
        "--download-url-base",
        type=str,
        default=_DEFAULT_DOWNLOAD_URL_BASE,
        help="HTTPS release base URL embedded in seraph.rb",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = ReleaseConfig(
            target=ReleaseTarget(args.target),
            output_dir=args.output_dir.resolve(),
            version=_validate_version(args.version),
            stage_only=bool(args.stage_only),
            require_binaries=bool(args.require_binaries),
            source_root=args.source_root.resolve(),
            download_url_base=_validate_download_url_base(args.download_url_base),
        )
        result = package_release(config)
    except (ValueError, FileNotFoundError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"package_release error: {exc}", file=sys.stderr)
        return 1

    print(f"Staged release: {result.staging.staging_dir}")
    print(f"Checksums: {result.checksums_path}")
    if result.linux_tarball_path is not None:
        print(f"Linux tarball: {result.linux_tarball_path}")
    if result.appdir_path is not None:
        print(f"Linux AppDir: {result.appdir_path}")
    if result.macos_dmg_path is not None:
        print(f"macOS DMG: {result.macos_dmg_path}")
    if result.homebrew_formula_path is not None:
        print(f"Homebrew formula: {result.homebrew_formula_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
