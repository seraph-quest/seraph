#!/usr/bin/env python3
"""Bump the canonical Seraph VERSION and all tracked manifests/lockfile root entries (#1738)."""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path


def _load_check_versions():
    script_path = Path(__file__).resolve().with_name("check_versions.py")
    spec = importlib.util.spec_from_file_location("_seraph_check_versions", script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {script_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_cv = _load_check_versions()
JSON_MANIFESTS = _cv.JSON_MANIFESTS
NPM_LOCKFILES = _cv.NPM_LOCKFILES
SEMVER_RE = _cv.SEMVER_RE
WORKSPACE_RUST_CRATES = _cv.WORKSPACE_RUST_CRATES
check_repo_versions = _cv.check_repo_versions


def _replace_once(path: Path, pattern: re.Pattern[str], replacement: str) -> None:
    text = path.read_text(encoding="utf-8")
    updated, count = pattern.subn(replacement, text, count=1)
    if count != 1:
        raise RuntimeError(f"Expected 1 match in {path}, found {count}")
    path.write_text(updated, encoding="utf-8")


def _update_json_version(path: Path, new_version: str) -> None:
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    data["version"] = new_version
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _update_package_lock(path: Path, new_version: str, linked_pixel_ui_key: str | None) -> None:
    if not path.is_file():
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    data["version"] = new_version
    packages = data.get("packages")
    if isinstance(packages, dict):
        if "" in packages and isinstance(packages[""], dict):
            packages[""]["version"] = new_version
        if linked_pixel_ui_key and linked_pixel_ui_key in packages and isinstance(packages[linked_pixel_ui_key], dict):
            packages[linked_pixel_ui_key]["version"] = new_version
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _update_cargo_lock(path: Path, new_version: str) -> None:
    if not path.is_file():
        return
    text = path.read_text(encoding="utf-8")
    for crate in sorted(WORKSPACE_RUST_CRATES):
        pattern = re.compile(
            rf'(\[\[package\]\]\nname = "{re.escape(crate)}"\nversion = ")([^"]+)(")',
            re.MULTILINE,
        )
        text, count = pattern.subn(rf"\g<1>{new_version}\g<3>", text, count=1)
        if count != 1:
            raise RuntimeError(f"Expected 1 Cargo.lock entry for {crate}, found {count}")
    path.write_text(text, encoding="utf-8")


def bump_repo_version(root: Path, new_version: str) -> None:
    if not SEMVER_RE.fullmatch(new_version):
        raise ValueError(
            f"Version must be strict X.Y.Z without leading zeros or v-prefix, got {new_version!r}"
        )

    (root / "VERSION").write_text(f"{new_version}\n", encoding="utf-8")

    # backend/pyproject.toml
    _replace_once(
        root / "backend/pyproject.toml",
        re.compile(r'^(\[project\]\nname = "backend"\nversion = ")([^"]+)(")', re.MULTILINE),
        rf"\g<1>{new_version}\g<3>",
    )

    # backend/uv.lock (root package only)
    uv_lock = root / "backend/uv.lock"
    if uv_lock.is_file():
        _replace_once(
            uv_lock,
            re.compile(r'(\[\[package\]\]\nname = "backend"\nversion = ")([^"]+)(")', re.MULTILINE),
            rf"\g<1>{new_version}\g<3>",
        )

    # JSON manifests
    for rel in JSON_MANIFESTS:
        _update_json_version(root / rel, new_version)

    # frontend/src/config/release.ts
    _replace_once(
        root / "frontend/src/config/release.ts",
        re.compile(r'(export const SERAPH_RELEASE_VERSION = "v)([^"]+)(";)'),
        rf"\g<1>{new_version}\g<3>",
    )

    # seraph-rs/Cargo.toml
    _replace_once(
        root / "seraph-rs/Cargo.toml",
        re.compile(r'^(\[workspace\.package\]\nversion = ")([^"]+)(")', re.MULTILINE),
        rf"\g<1>{new_version}\g<3>",
    )

    # Lockfiles
    for lock_rel, linked_key in NPM_LOCKFILES:
        _update_package_lock(root / lock_rel, new_version, linked_key)
    _update_cargo_lock(root / "seraph-rs/Cargo.lock", new_version)

    # Optional preview fixture & openapi schema metadata (structured JSON updates)
    fixture = root / "frontend/preview/fixtures/runtime_status.json"
    if fixture.is_file():
        fdata = json.loads(fixture.read_text(encoding="utf-8"))
        fdata["version"] = new_version
        fdata["build_id"] = f"SERAPH_PRIME_v{new_version}"
        fixture.write_text(json.dumps(fdata, indent=1) + "\n", encoding="utf-8")

    coach_schema = root / "frontend/src/lib/coach.schema.json"
    if coach_schema.is_file():
        sdata = json.loads(coach_schema.read_text(encoding="utf-8"))
        if isinstance(sdata.get("info"), dict):
            sdata["info"]["version"] = new_version
        coach_schema.write_text(json.dumps(sdata, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="New version in X.Y.Z format (e.g. 2026.12.6)")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    try:
        bump_repo_version(args.root, args.version)
    except (ValueError, RuntimeError) as exc:
        print(f"bump_version error: {exc}", file=sys.stderr)
        return 1
    errors = check_repo_versions(args.root)
    if errors:
        print("bump_version verification FAILED:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    print(f"Bumped Seraph manifests to {args.version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
