#!/usr/bin/env bash
set -euo pipefail

# Build an unsigned Seraph.ipa for free-Apple-ID SideStore installation.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
GEN_APPLE="${APP_DIR}/src-tauri/gen/apple"

cd "${APP_DIR}"
if [ ! -d "${GEN_APPLE}" ]; then
  ./node_modules/.bin/tauri ios init
fi

if [ -d "${GEN_APPLE}/seraph-app_iOS" ]; then
  IOS_SCHEME="seraph-app_iOS"
else
  ios_count=0
  ios_match=""
  shopt -s nullglob
  for candidate in "${GEN_APPLE}"/*_iOS; do
    if [ -d "${candidate}" ]; then
      ios_count=$((ios_count + 1))
      ios_match="${candidate}"
    fi
  done
  shopt -u nullglob
  if [ "${ios_count}" -ne 1 ]; then
    echo "Error: expected exactly one *_iOS target directory under ${GEN_APPLE}, found ${ios_count}" >&2
    exit 1
  fi
  IOS_SCHEME="$(basename -- "${ios_match}")"
fi

IOS_TARGET_DIR="${GEN_APPLE}/${IOS_SCHEME}"
INFO_PLIST="${IOS_TARGET_DIR}/Info.plist"
if [ ! -f "${INFO_PLIST}" ]; then
  echo "Error: expected generated Info.plist at ${INFO_PLIST}" >&2
  exit 1
fi

verify_seraph_url_scheme() {
  local plist_path="$1"
  python3 - "${plist_path}" <<'PY'
import plistlib, sys
from pathlib import Path
data = plistlib.loads(Path(sys.argv[1]).read_bytes())
schemes = {
    s.lower()
    for entry in (data.get("CFBundleURLTypes") or [])
    if isinstance(entry, dict)
    for s in (entry.get("CFBundleURLSchemes") or [])
    if isinstance(s, str)
}
if "seraph" not in schemes:
    raise SystemExit(f"Error: Info.plist missing 'seraph' URL scheme: {sys.argv[1]}")
PY
}

python3 "${SCRIPT_DIR}/strip_push_entitlement.py" \
  --merge-plist "${APP_DIR}/src-tauri/Info.ios.plist" "${INFO_PLIST}"

# Fail closed if the merged Info.plist does not declare the `seraph` URL scheme for `seraph://pair#`.
verify_seraph_url_scheme "${INFO_PLIST}"

strip_entitlements() {
  local found=0
  for ent in "${IOS_TARGET_DIR}"/*.entitlements; do
    if [ -f "${ent}" ]; then
      found=1
      python3 "${SCRIPT_DIR}/strip_push_entitlement.py" "${ent}"
    fi
  done
  if [ "${found}" -eq 0 ]; then
    echo "Note: no *.entitlements files in ${IOS_TARGET_DIR} (free-Apple-ID withoutPushEntitlement)."
  fi
}

strip_entitlements

shopt -s nullglob
for old_archive in "${GEN_APPLE}"/build/*.xcarchive; do
  if [ -d "${old_archive}" ]; then
    rm -rf "${old_archive}"
  fi
done
shopt -u nullglob
CARGO_BUILD_JOBS="${CARGO_BUILD_JOBS:-2}" ./node_modules/.bin/tauri ios build \
  --no-sign --archive-only --ci --target aarch64

archive_count=0
ARCHIVE_DIR=""
shopt -s nullglob
for candidate in "${GEN_APPLE}"/build/*.xcarchive; do
  if [ -d "${candidate}" ]; then
    archive_count=$((archive_count + 1))
    ARCHIVE_DIR="${candidate}"
  fi
done
shopt -u nullglob
if [ "${archive_count}" -ne 1 ]; then
  echo "Error: expected exactly one *.xcarchive directory under ${GEN_APPLE}/build, found ${archive_count}" >&2
  exit 1
fi

strip_entitlements
BUILT_APP="${ARCHIVE_DIR}/Products/Applications/Seraph.app"
python3 "${SCRIPT_DIR}/strip_push_entitlement.py" --verify-ios-app "${BUILT_APP}"
if [ -f "${BUILT_APP}/Info.plist" ]; then
  verify_seraph_url_scheme "${BUILT_APP}/Info.plist"
fi

rm -rf "${APP_DIR}/build/Payload" "${APP_DIR}/build/Seraph.ipa"
mkdir -p "${APP_DIR}/build/Payload"
cp -R "${BUILT_APP}" "${APP_DIR}/build/Payload/"
(cd "${APP_DIR}/build" && zip -qry Seraph.ipa Payload)
ls -lh "${APP_DIR}/build/Seraph.ipa"
