#!/usr/bin/env bash
set -euo pipefail

# Build an unsigned Seraph.ipa for free-Apple-ID SideStore installation.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
GEN_APPLE="${APP_DIR}/src-tauri/gen/apple"
ARCHIVE_DIR="${APP_DIR}/build/Seraph.xcarchive"

cd "${APP_DIR}"
if [ ! -d "${GEN_APPLE}" ]; then
  ./node_modules/.bin/tauri ios init
fi

INFO_PLIST="${GEN_APPLE}/Seraph_iOS/Info.plist"
if [ ! -f "${INFO_PLIST}" ]; then
  echo "Error: expected generated Info.plist at ${INFO_PLIST}" >&2
  exit 1
fi

python3 "${SCRIPT_DIR}/strip_push_entitlement.py" \
  --merge-plist "${APP_DIR}/src-tauri/Info.ios.plist" "${INFO_PLIST}"

strip_entitlements() {
  local found=0
  for ent in "${GEN_APPLE}"/Seraph_iOS/*.entitlements; do
    if [ -f "${ent}" ]; then
      found=1
      python3 "${SCRIPT_DIR}/strip_push_entitlement.py" "${ent}"
    fi
  done
  if [ "${found}" -eq 0 ]; then
    echo "Note: no *.entitlements files in ${GEN_APPLE}/Seraph_iOS (free-Apple-ID withoutPushEntitlement)."
  fi
}

strip_entitlements

npm run build

rm -rf "${ARCHIVE_DIR}"
CARGO_BUILD_JOBS="${CARGO_BUILD_JOBS:-2}" xcodebuild \
  -workspace "${GEN_APPLE}"/*.xcworkspace \
  -scheme "Seraph_iOS" \
  -configuration Release \
  -sdk iphoneos \
  -destination 'generic/platform=iOS' \
  -archivePath "${ARCHIVE_DIR}" \
  CODE_SIGNING_ALLOWED=NO CODE_SIGNING_REQUIRED=NO CODE_SIGNING_IDENTITY="" \
  archive

strip_entitlements
BUILT_APP="${ARCHIVE_DIR}/Products/Applications/Seraph.app"
python3 "${SCRIPT_DIR}/strip_push_entitlement.py" --verify-ios-app "${BUILT_APP}"

rm -rf "${APP_DIR}/build/Payload" "${APP_DIR}/build/Seraph.ipa"
mkdir -p "${APP_DIR}/build/Payload"
cp -R "${BUILT_APP}" "${APP_DIR}/build/Payload/"
(cd "${APP_DIR}/build" && zip -qry Seraph.ipa Payload)
ls -lh "${APP_DIR}/build/Seraph.ipa"
