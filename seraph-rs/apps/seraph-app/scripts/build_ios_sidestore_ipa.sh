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
  IOS_SCHEME=""
  for candidate in "${GEN_APPLE}"/*_iOS; do
    if [ -d "${candidate}" ]; then
      IOS_SCHEME="$(basename "${candidate}")"
      break
    fi
  done
fi
if [ -z "${IOS_SCHEME}" ]; then
  echo "Error: could not locate generated *_iOS target directory under ${GEN_APPLE}" >&2
  exit 1
fi

IOS_TARGET_DIR="${GEN_APPLE}/${IOS_SCHEME}"
ARCHIVE_DIR="${GEN_APPLE}/build/${IOS_SCHEME}.xcarchive"
INFO_PLIST="${IOS_TARGET_DIR}/Info.plist"
if [ ! -f "${INFO_PLIST}" ]; then
  echo "Error: expected generated Info.plist at ${INFO_PLIST}" >&2
  exit 1
fi

python3 "${SCRIPT_DIR}/strip_push_entitlement.py" \
  --merge-plist "${APP_DIR}/src-tauri/Info.ios.plist" "${INFO_PLIST}"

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

rm -rf "${ARCHIVE_DIR}"
CARGO_BUILD_JOBS="${CARGO_BUILD_JOBS:-2}" ./node_modules/.bin/tauri ios build \
  --no-sign --archive-only --ci --target aarch64

if [ ! -d "${ARCHIVE_DIR}" ]; then
  ARCHIVE_DIR=""
  for candidate in "${GEN_APPLE}"/build/*.xcarchive; do
    if [ -d "${candidate}" ]; then
      ARCHIVE_DIR="${candidate}"
      break
    fi
  done
fi
if [ -z "${ARCHIVE_DIR}" ] || [ ! -d "${ARCHIVE_DIR}" ]; then
  echo "Error: expected iOS xcarchive under ${GEN_APPLE}/build" >&2
  exit 1
fi

strip_entitlements
BUILT_APP="${ARCHIVE_DIR}/Products/Applications/Seraph.app"
python3 "${SCRIPT_DIR}/strip_push_entitlement.py" --verify-ios-app "${BUILT_APP}"

rm -rf "${APP_DIR}/build/Payload" "${APP_DIR}/build/Seraph.ipa"
mkdir -p "${APP_DIR}/build/Payload"
cp -R "${BUILT_APP}" "${APP_DIR}/build/Payload/"
(cd "${APP_DIR}/build" && zip -qry Seraph.ipa Payload)
ls -lh "${APP_DIR}/build/Seraph.ipa"
