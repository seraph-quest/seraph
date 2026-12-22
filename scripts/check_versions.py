#!/usr/bin/env python3
"""Verify that all Seraph release manifests match the canonical root VERSION file (#1738)."""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path

SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
RELEASE_TS_RE = re.compile(r'export const SERAPH_RELEASE_VERSION = "v([^"]+)";')
HARDCODED_APP_VERSION_RE = re.compile(r'version\s*=\s*["\']\d+\.\d+\.\d+[^"\']*["\']')
HARDCODED_OPERATOR_VERSION_RE = re.compile(
    r'["\'](?:version|build_id)["\']\s*:\s*["\'](?:SERAPH_PRIME_v)?\d+\.\d+\.\d+[^"\']*["\']'
)

JSON_MANIFESTS = (
    "frontend/package.json",
    "packages/pixel-ui/package.json",
    "seraph-rs/apps/seraph-app/package.json",
    "seraph-rs/apps/seraph-app/src-tauri/tauri.conf.json",
)
NPM_LOCKFILES = (
    ("frontend/package-lock.json", "../packages/pixel-ui"),
    ("packages/pixel-ui/package-lock.json", None),
    ("seraph-rs/apps/seraph-app/package-lock.json", "../../../packages/pixel-ui"),
)
WORKSPACE_RUST_CRATES = frozenset({
    "seraph-protocol",
    "seraph-mcp-host",
    "seraph-daemon",
    "seraph-core",
    "seraph-app",
})


def read_canonical_version(root: Path) -> str:
    version_path = root / "VERSION"
    if not version_path.is_file():
        raise ValueError(f"Missing canonical version file: {version_path}")
    version = version_path.read_text(encoding="utf-8").strip()
    if not SEMVER_RE.fullmatch(version):
        raise ValueError(
            f"VERSION must be strict X.Y.Z without leading zeros or v-prefix, got {version!r}"
        )
    return version


def check_repo_versions(root: Path) -> list[str]:
    errors: list[str] = []
    try:
        expected = read_canonical_version(root)
    except ValueError as exc:
        return [str(exc)]

    # 1. backend/pyproject.toml
    pyproject_path = root / "backend/pyproject.toml"
    if not pyproject_path.is_file():
        errors.append("Missing backend/pyproject.toml")
    else:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        actual = data.get("project", {}).get("version")
        if actual != expected:
            errors.append(f"backend/pyproject.toml: expected {expected!r}, got {actual!r}")

    # 2. JSON manifests
    for rel in JSON_MANIFESTS:
        path = root / rel
        if not path.is_file():
            errors.append(f"Missing {rel}")
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        actual = data.get("version")
        if actual != expected:
            errors.append(f"{rel}: expected {expected!r}, got {actual!r}")

    # 3. frontend/src/config/release.ts
    release_ts = root / "frontend/src/config/release.ts"
    if not release_ts.is_file():
        errors.append("Missing frontend/src/config/release.ts")
    else:
        match = RELEASE_TS_RE.search(release_ts.read_text(encoding="utf-8"))
        actual = match.group(1) if match else None
        if actual != expected:
            errors.append(f"frontend/src/config/release.ts: expected v{expected}, got {actual!r}")

    # 4. seraph-rs/Cargo.toml
    cargo_toml = root / "seraph-rs/Cargo.toml"
    if not cargo_toml.is_file():
        errors.append("Missing seraph-rs/Cargo.toml")
    else:
        data = tomllib.loads(cargo_toml.read_text(encoding="utf-8"))
        actual = data.get("workspace", {}).get("package", {}).get("version")
        if actual != expected:
            errors.append(f"seraph-rs/Cargo.toml: expected {expected!r}, got {actual!r}")

    # 5. Lockfiles (required, exact single workspace entry per package)
    uv_lock = root / "backend/uv.lock"
    if not uv_lock.is_file():
        errors.append("Missing backend/uv.lock")
    else:
        data = tomllib.loads(uv_lock.read_text(encoding="utf-8"))
        pkgs = [p for p in data.get("package", []) if p.get("name") == "backend"]
        if len(pkgs) != 1:
            errors.append(f"backend/uv.lock: expected 1 'backend' package entry, found {len(pkgs)}")
        elif pkgs[0].get("version") != expected:
            errors.append(f"backend/uv.lock (backend): expected {expected!r}, got {pkgs[0].get('version')!r}")

    for lock_rel, linked_pixel_ui_key in NPM_LOCKFILES:
        lock_path = root / lock_rel
        if not lock_path.is_file():
            errors.append(f"Missing {lock_rel}")
            continue
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        if data.get("version") != expected:
            errors.append(f"{lock_rel} (top-level): expected {expected!r}, got {data.get('version')!r}")
        packages = data.get("packages", {})
        root_pkg = packages.get("", {})
        if root_pkg.get("version") != expected:
            errors.append(f"{lock_rel} (packages['']): expected {expected!r}, got {root_pkg.get('version')!r}")
        if linked_pixel_ui_key is not None:
            linked_pkg = packages.get(linked_pixel_ui_key, {})
            if linked_pkg.get("version") != expected:
                errors.append(
                    f"{lock_rel} (packages[{linked_pixel_ui_key!r}]): "
                    f"expected {expected!r}, got {linked_pkg.get('version')!r}"
                )

    cargo_lock = root / "seraph-rs/Cargo.lock"
    if not cargo_lock.is_file():
        errors.append("Missing seraph-rs/Cargo.lock")
    else:
        data = tomllib.loads(cargo_lock.read_text(encoding="utf-8"))
        by_name: dict[str, list[dict[str, object]]] = {}
        for pkg in data.get("package", []):
            name = pkg.get("name")
            if isinstance(name, str) and name in WORKSPACE_RUST_CRATES:
                by_name.setdefault(name, []).append(pkg)
        for crate in sorted(WORKSPACE_RUST_CRATES):
            matches = by_name.get(crate, [])
            if len(matches) != 1:
                errors.append(f"seraph-rs/Cargo.lock ({crate}): expected 1 entry, found {len(matches)}")
            elif matches[0].get("version") != expected:
                errors.append(
                    f"seraph-rs/Cargo.lock ({crate}): expected {expected!r}, got {matches[0].get('version')!r}"
                )

    # 6. Preview fixture & OpenAPI schema metadata (when present)
    fixture = root / "frontend/preview/fixtures/runtime_status.json"
    if fixture.is_file():
        fdata = json.loads(fixture.read_text(encoding="utf-8"))
        if fdata.get("version") != expected:
            errors.append(
                f"frontend/preview/fixtures/runtime_status.json (version): expected {expected!r}, got {fdata.get('version')!r}"
            )
        expected_build_id = f"SERAPH_PRIME_v{expected}"
        if fdata.get("build_id") != expected_build_id:
            errors.append(
                f"frontend/preview/fixtures/runtime_status.json (build_id): "
                f"expected {expected_build_id!r}, got {fdata.get('build_id')!r}"
            )

    coach_schema = root / "frontend/src/lib/coach.schema.json"
    if coach_schema.is_file():
        sdata = json.loads(coach_schema.read_text(encoding="utf-8"))
        actual_schema_ver = sdata.get("info", {}).get("version")
        if actual_schema_ver != expected:
            errors.append(
                f"frontend/src/lib/coach.schema.json (info.version): expected {expected!r}, got {actual_schema_ver!r}"
            )

    # 7. Guard against hardcoded version literals in app.py / operator.py
    app_py = root / "backend/src/app.py"
    if app_py.is_file() and HARDCODED_APP_VERSION_RE.search(app_py.read_text(encoding="utf-8")):
        errors.append("backend/src/app.py: hardcoded version literal found; use SERAPH_VERSION")

    operator_py = root / "backend/src/api/operator.py"
    if operator_py.is_file() and HARDCODED_OPERATOR_VERSION_RE.search(operator_py.read_text(encoding="utf-8")):
        errors.append(
            "backend/src/api/operator.py: hardcoded version/build_id literal found; use SERAPH_VERSION/SERAPH_BUILD_ID"
        )

    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    errors = check_repo_versions(args.root)
    if errors:
        print("version check: FAILED", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    version = read_canonical_version(args.root)
    print(f"version check: ok ({version})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
