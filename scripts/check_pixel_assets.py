#!/usr/bin/env python3
"""Validate governed Retina @2x RGBA PNG assets against assets/asset-manifest.json."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from enum import Enum
import json
from pathlib import Path, PurePosixPath
import struct
import sys
import zlib


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
IHDR_LENGTH = 13
IHDR_CHUNK_TYPE = b"IHDR"
SUPPORTED_MANIFEST_VERSION = 1
REQUIRED_ASSET_FIELDS = ("path", "role", "width", "height", "mode", "render_mode")


class AssetMode(str, Enum):
    RGBA = "RGBA"


class RenderMode(str, Enum):
    RETINA_SMOOTH = "retina_smooth"
    TEMPLATE_2X = "template_2x"


MODE_COLOR_TYPE: dict[AssetMode, int] = {
    AssetMode.RGBA: 6,
}

EXPECTED_BIT_DEPTH = 8


@dataclass(frozen=True)
class PngHeader:
    width: int
    height: int
    bit_depth: int
    color_type: int


@dataclass(frozen=True)
class AssetEntry:
    path: str
    role: str
    width: int
    height: int
    mode: AssetMode
    render_mode: RenderMode


def _is_positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _has_symlink_component(root: Path, rel_posix: str) -> bool:
    current = root
    for part in rel_posix.split("/"):
        current = current / part
        if current.is_symlink():
            return True
    return False


def _is_safe_rel_posix_path(raw: str) -> bool:
    if not raw or "\\" in raw:
        return False
    posix = PurePosixPath(raw)
    if posix.is_absolute():
        return False
    if any(part in {"", ".", ".."} for part in raw.split("/")):
        return False
    return str(posix) == raw


def read_png_header(path: Path) -> tuple[PngHeader | None, str | None]:
    """Read and minimally validate the PNG signature and IHDR chunk."""
    try:
        with path.open("rb") as handle:
            data = handle.read(33)
    except OSError as exc:
        return None, f"unreadable file ({exc})"

    if len(data) < 33:
        return None, f"truncated PNG header ({len(data)} bytes)"

    if data[:8] != PNG_SIGNATURE:
        return None, "invalid PNG signature"

    chunk_length, chunk_type = struct.unpack(">I4s", data[8:16])
    if chunk_type != IHDR_CHUNK_TYPE:
        return None, f"first chunk is {chunk_type!r}, expected b'IHDR'"
    if chunk_length != IHDR_LENGTH:
        return None, f"invalid IHDR length {chunk_length}, expected {IHDR_LENGTH}"

    width, height, bit_depth, color_type, compression, filter_method, interlace = struct.unpack(
        ">IIBBBBB", data[16:29]
    )
    if compression != 0:
        return None, f"unsupported PNG compression method {compression}, expected 0"
    if filter_method != 0:
        return None, f"unsupported PNG filter method {filter_method}, expected 0"
    if interlace not in (0, 1):
        return None, f"unsupported PNG interlace method {interlace}, expected 0 or 1"

    (stored_crc,) = struct.unpack(">I", data[29:33])
    computed_crc = zlib.crc32(data[12:29]) & 0xFFFFFFFF
    if computed_crc != stored_crc:
        return (
            None,
            f"IHDR CRC32 mismatch (got 0x{stored_crc:08x}, expected 0x{computed_crc:08x})",
        )

    return PngHeader(width=width, height=height, bit_depth=bit_depth, color_type=color_type), None


def _load_manifest(manifest_path: Path) -> tuple[list[str], list[AssetEntry], list[str]]:
    errors: list[str] = []
    if not manifest_path.is_file():
        return [], [], [f"manifest not found: {manifest_path}"]

    try:
        raw_text = manifest_path.read_text(encoding="utf-8")
        payload = json.loads(raw_text)
    except (OSError, json.JSONDecodeError) as exc:
        return [], [], [f"failed to parse manifest {manifest_path}: {exc}"]

    if not isinstance(payload, dict):
        return [], [], ["manifest root must be a JSON object"]

    version = payload.get("version")
    if (
        not isinstance(version, int)
        or isinstance(version, bool)
        or version != SUPPORTED_MANIFEST_VERSION
    ):
        errors.append(
            f"unsupported manifest version {version!r}, expected {SUPPORTED_MANIFEST_VERSION}"
        )

    raw_dirs = payload.get("governed_directories")
    governed_dirs: list[str] = []
    seen_dirs: set[str] = set()
    if not isinstance(raw_dirs, list) or not raw_dirs:
        errors.append("manifest 'governed_directories' must be a non-empty list of strings")
    else:
        for idx, item in enumerate(raw_dirs):
            if not isinstance(item, str) or not _is_safe_rel_posix_path(item):
                errors.append(
                    f"governed_directories[{idx}] must be a safe repo-relative POSIX path, got {item!r}"
                )
                continue
            if item in seen_dirs:
                errors.append(f"duplicate governed directory: {item}")
                continue
            seen_dirs.add(item)
            governed_dirs.append(item)

    raw_assets = payload.get("assets")
    assets: list[AssetEntry] = []
    seen_paths: set[str] = set()
    if not isinstance(raw_assets, list):
        errors.append("manifest 'assets' must be a list")
    else:
        for idx, item in enumerate(raw_assets):
            prefix = f"assets[{idx}]"
            if not isinstance(item, dict):
                errors.append(f"{prefix} must be a JSON object")
                continue

            missing = [field for field in REQUIRED_ASSET_FIELDS if field not in item]
            if missing:
                errors.append(f"{prefix} missing required fields: {', '.join(missing)}")
                continue

            path_value = item["path"]
            if not isinstance(path_value, str) or not _is_safe_rel_posix_path(path_value):
                errors.append(f"{prefix}.path must be a safe repo-relative POSIX path, got {path_value!r}")
                continue
            if path_value in seen_paths:
                errors.append(f"duplicate asset path in manifest: {path_value}")
                continue
            seen_paths.add(path_value)

            role_value = item["role"]
            if not isinstance(role_value, str) or not role_value.strip():
                errors.append(f"{path_value}: invalid role {role_value!r}")
                continue

            width_value = item["width"]
            height_value = item["height"]
            if not _is_positive_int(width_value) or not _is_positive_int(height_value):
                errors.append(
                    f"{path_value}: width and height must be positive integers, got {width_value!r}x{height_value!r}"
                )
                continue

            raw_mode = item["mode"]
            try:
                mode_value = AssetMode(raw_mode)
            except ValueError:
                valid_modes = ", ".join(m.value for m in AssetMode)
                errors.append(f"{path_value}: invalid mode {raw_mode!r} (expected one of: {valid_modes})")
                continue

            raw_render_mode = item["render_mode"]
            try:
                render_mode_value = RenderMode(raw_render_mode)
            except ValueError:
                valid_render_modes = ", ".join(rm.value for rm in RenderMode)
                errors.append(
                    f"{path_value}: invalid render_mode {raw_render_mode!r} "
                    f"(expected one of: {valid_render_modes})"
                )
                continue

            assets.append(
                AssetEntry(
                    path=path_value,
                    role=role_value,
                    width=width_value,
                    height=height_value,
                    mode=mode_value,
                    render_mode=render_mode_value,
                )
            )

    return governed_dirs, assets, errors


def check_assets(root: Path, manifest_path: Path) -> tuple[list[str], int, int]:
    governed_dirs, assets, errors = _load_manifest(manifest_path)
    root_resolved = root.resolve()

    manifested_paths = {entry.path for entry in assets}
    governed_prefixes = tuple(f"{gd}/" for gd in governed_dirs)

    for entry in assets:
        if not entry.path.startswith(governed_prefixes):
            errors.append(f"{entry.path}: asset path is outside governed_directories")

        if _has_symlink_component(root_resolved, entry.path):
            errors.append(f"{entry.path}: symlinks are not allowed")
            continue

        file_path = (root_resolved / entry.path).resolve()
        try:
            file_path.relative_to(root_resolved)
        except ValueError:
            errors.append(f"{entry.path}: resolves outside repository root")
            continue

        if not file_path.exists():
            errors.append(f"{entry.path}: missing file")
            continue
        if not file_path.is_file():
            errors.append(f"{entry.path}: path is not a regular file")
            continue

        header, read_error = read_png_header(file_path)
        if read_error is not None or header is None:
            errors.append(f"{entry.path}: {read_error}")
            continue

        if header.bit_depth != EXPECTED_BIT_DEPTH:
            errors.append(
                f"{entry.path}: bit_depth is {header.bit_depth}, expected {EXPECTED_BIT_DEPTH}"
            )

        expected_color_type = MODE_COLOR_TYPE[entry.mode]
        if header.color_type != expected_color_type:
            errors.append(
                f"{entry.path}: color_type is {header.color_type}, expected {expected_color_type} ({entry.mode.value})"
            )

        if header.width != entry.width or header.height != entry.height:
            errors.append(
                f"{entry.path}: dimensions {header.width}x{header.height}, expected {entry.width}x{entry.height}"
            )

    for rel_dir in governed_dirs:
        if _has_symlink_component(root_resolved, rel_dir):
            errors.append(f"{rel_dir}: governed directory path contains a symlink")
            continue

        dir_path = (root_resolved / rel_dir).resolve()
        try:
            dir_path.relative_to(root_resolved)
        except ValueError:
            errors.append(f"{rel_dir}: governed directory resolves outside repository root")
            continue

        if not dir_path.is_dir():
            errors.append(f"{rel_dir}: governed directory does not exist")
            continue

        for candidate in sorted(dir_path.rglob("*")):
            rel_posix = candidate.relative_to(root_resolved).as_posix()
            if candidate.is_symlink():
                errors.append(f"{rel_posix}: symlink is not allowed in governed directory {rel_dir}")
                continue
            if not candidate.is_file() or candidate.suffix.lower() != ".png":
                continue
            if rel_posix not in manifested_paths:
                errors.append(f"{rel_posix}: unlisted PNG in governed directory {rel_dir}")

    return errors, len(assets), len(governed_dirs)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    default_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description="Validate governed PNG assets against assets/asset-manifest.json."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=default_root,
        help="Repository root directory (defaults to parent of scripts/).",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Manifest JSON path (defaults to <root>/assets/asset-manifest.json).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    root = args.root.resolve()
    manifest_path = (
        args.manifest.resolve()
        if args.manifest is not None
        else root / "assets" / "asset-manifest.json"
    )

    errors, asset_count, dir_count = check_assets(root, manifest_path)
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        print(f"pixel asset check failed with {len(errors)} error(s).", file=sys.stderr)
        return 1

    print(
        f"OK: verified {asset_count} PNG asset(s) across {dir_count} governed directories "
        f"using {manifest_path}."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
