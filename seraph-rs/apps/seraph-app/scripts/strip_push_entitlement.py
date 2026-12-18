#!/usr/bin/env python3
"""Ensure iOS entitlements remain free-Apple-ID SideStore compatible (withoutPushEntitlement).

Removes any `aps-environment` key from an `.entitlements` plist and verifies
that `aps-environment` does not appear in the final output.
"""

from __future__ import annotations

import plistlib
import sys
from pathlib import Path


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


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("Usage: strip_push_entitlement.py <path/to/Seraph.entitlements>", file=sys.stderr)
        return 2
    target = Path(argv[1])
    if not target.is_file():
        print(f"Entitlements file not found: {target}", file=sys.stderr)
        return 1
    changed = strip_push_entitlement(target)
    print(f"Verified SideStore compatibility ({'stripped' if changed else 'clean'}): {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
