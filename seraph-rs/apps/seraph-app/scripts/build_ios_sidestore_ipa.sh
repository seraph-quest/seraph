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

cp src-tauri/Info.ios.plist "${GEN_APPLE}/Seraph_iOS/Info.plist" 2>/dev/null || true

for ent in "${GEN_APPLE}"/Seraph_iOS/*.entitlements; do
  [ -f "${ent}" ] && python3 "${SCRIPT_DIR}/strip_push_entitlement.py" "${ent}"
done

npm run build
CARGO_BUILD_JOBS=2 ./node_modules/.bin/tauri ios build --export-method debugging --ci || true

ARCHIVE_DIR="${APP_DIR}/build/Seraph.xcarchive"
if [ -d "${GEN_APPLE}" ]; then
  xcodebuild \
    -workspace "${GEN_APPLE}"/*.xcworkspace \
    -scheme "Seraph_iOS" \
    -configuration Release \
    -sdk iphoneos \
    -destination 'generic/platform=iOS' \
    -archivePath "${ARCHIVE_DIR}" \
    CODE_SIGNING_ALLOWED=NO CODE_SIGNING_REQUIRED=NO CODE_SIGN_IDENTITY="" \
    archive
  rm -rf "${APP_DIR}/build/Payload" "${APP_DIR}/build/Seraph.ipa"
  mkdir -p "${APP_DIR}/build/Payload"
  cp -R "${ARCHIVE_DIR}/Products/Applications/Seraph.app" "${APP_DIR}/build/Payload/"
  (cd "${APP_DIR}/build" && zip -qry Seraph.ipa Payload)
  ls -lh "${APP_DIR}/build/Seraph.ipa"
fi
