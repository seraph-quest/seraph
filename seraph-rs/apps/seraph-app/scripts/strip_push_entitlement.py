#!/usr/bin/env python3
"""SideStore iOS plist & entitlement hygiene helpers (withoutPushEntitlement).

Modes:
  1. `strip_push_entitlement.py <Seraph.entitlements>`
     Removes any `aps-environment` key from an `.entitlements` plist and
     verifies `aps-environment` does not appear in the resulting file.
  2. `strip_push_entitlement.py --merge-plist <Info.ios.plist> <generated/Info.plist>`
     Merges iOS usage/URL keys into Tauri's generated `Info.plist` without
     overwriting bundle identity keys (`CFBundleExecutable`, `CFBundleIdentifier`, ...).
  3. `strip_push_entitlement.py --verify-ios-app <Seraph.app>`
     Checks the built iOS `.app` bundle's `Info.plist` and any embedded
     `.entitlements` / `archived-expanded-entitlements.xcent` for SideStore safety.
"""

from __future__ import annotations

import plistlib
import sys
from pathlib import Path

_REQUIRED_IOS_USAGE_KEYS = (
    "CFBundleIdentifier",
    "CFBundleExecutable",
    "NSCameraUsageDescription",
    "NSMicrophoneUsageDescription",
    "NSSpeechRecognitionUsageDescription",
)


def strip_push_entitlement(path: Path) -> bool:
    """Remove `aps-environment` if present. Returns True if modified."""
    with path.open("rb") as fh:
        data = plistlib.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Expected dict plist in {path}")
    removed = data.pop("aps-environment", None) is not None
    if removed:
        with path.open("wb") as fh:
            plistlib.dump(data, fh)
    text = path.read_text(encoding="utf-8", errors="replace")
    if "aps-environment" in text:
        raise AssertionError(f"aps-environment still present in {path}")
    return removed


def _url_type_key(entry: dict) -> tuple[str, tuple[str, ...]]:
    schemes = entry.get("CFBundleURLSchemes") or []
    return (
        str(entry.get("CFBundleURLName") or ""),
        tuple(str(s) for s in schemes if isinstance(s, str)),
    )


def merge_ios_plist(src_plist: Path, dst_plist: Path) -> list[str]:
    """Merge extra iOS Info.plist keys from `src_plist` into `dst_plist` cleanly."""
    with src_plist.open("rb") as fh:
        src = plistlib.load(fh)
    with dst_plist.open("rb") as fh:
        dst = plistlib.load(fh)
    if not isinstance(src, dict) or not isinstance(dst, dict):
        raise ValueError("Both source and destination plists must be dictionaries")

    merged_keys: list[str] = []
    for key, val in src.items():
        if key == "CFBundleURLTypes" and isinstance(val, list) and isinstance(dst.get(key), list):
            existing = {
                _url_type_key(item)
                for item in dst[key]
                if isinstance(item, dict)
            }
            combined = list(dst[key])
            for entry in val:
                if isinstance(entry, dict) and _url_type_key(entry) not in existing:
                    combined.append(entry)
                    existing.add(_url_type_key(entry))
            dst[key] = combined
        else:
            dst[key] = val
        merged_keys.append(str(key))

    with dst_plist.open("wb") as fh:
        plistlib.dump(dst, fh)
    return merged_keys


def verify_ios_app(app_dir: Path) -> None:
    """Validate final `.app` bundle has core + permission Info keys and zero push entitlement."""
    info_path = app_dir / "Info.plist"
    if not info_path.is_file():
        raise FileNotFoundError(f"Missing Info.plist in {app_dir}")
    with info_path.open("rb") as fh:
        info = plistlib.load(fh)
    if not isinstance(info, dict):
        raise ValueError(f"Expected dict Info.plist in {app_dir}")
    missing = [key for key in _REQUIRED_IOS_USAGE_KEYS if not info.get(key)]
    if missing:
        raise AssertionError(f"Info.plist missing required keys: {', '.join(missing)}")

    for candidate in sorted(list(app_dir.glob("*.entitlements")) + list(app_dir.glob("*.xcent"))):
        with candidate.open("rb") as fh:
            ent = plistlib.load(fh)
        text = candidate.read_text(encoding="utf-8", errors="replace")
        if (isinstance(ent, dict) and "aps-environment" in ent) or "aps-environment" in text:
            raise AssertionError(f"aps-environment present in {candidate}")


def main(argv: list[str]) -> int:
    if len(argv) == 2:
        target = Path(argv[1])
        if not target.is_file():
            print(f"Entitlements file not found: {target}", file=sys.stderr)
            return 1
        changed = strip_push_entitlement(target)
        print(f"Verified SideStore compatibility ({'stripped' if changed else 'clean'}): {target}")
        return 0

    if len(argv) == 4 and argv[1] == "--merge-plist":
        src = Path(argv[2])
        dst = Path(argv[3])
        if not src.is_file() or not dst.is_file():
            print(f"Plist file missing: src={src} dst={dst}", file=sys.stderr)
            return 1
        keys = merge_ios_plist(src, dst)
        print(f"Merged iOS Info.plist keys ({len(keys)}): {dst}")
        return 0

    if len(argv) == 3 and argv[1] == "--verify-ios-app":
        app_dir = Path(argv[2])
        if not app_dir.is_dir():
            print(f"iOS .app bundle not found: {app_dir}", file=sys.stderr)
            return 1
        verify_ios_app(app_dir)
        print(f"Verified SideStore iOS .app bundle cleanly: {app_dir}")
        return 0

    print(
        "Usage:\n"
        "  strip_push_entitlement.py <path/to/Seraph.entitlements>\n"
        "  strip_push_entitlement.py --merge-plist <Info.ios.plist> <generated/Info.plist>\n"
        "  strip_push_entitlement.py --verify-ios-app <Seraph.app>",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
