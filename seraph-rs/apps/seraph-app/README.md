# Seraph App (`seraph-app`, Tauri 2 — macOS, Linux & iOS)

`seraph-rs/apps/seraph-app` is the Tauri 2 desktop and iOS shell (`quest.seraph.desktop`) sharing `@seraph/pixel-ui` and `seraph-rs/crates/seraph-core`.

- **Desktop (macOS / Linux):** renders the full RPG cockpit plus the floating NSPanel HUD (`src-tauri/tauri.conf.json`, `src-tauri/src/platform_macos.rs`, `src-tauri/src/platform_linux.rs`).
- **iOS (SideStore free-Apple-ID sideloading):** renders the Coach-scoped companion over Tailscale HTTPS with local notifications, on-device iOS speech dictation, and the `"Talk to Seraph"` Action Button shortcut (`src-tauri/src/platform_ios.rs`, `src-tauri/Info.ios.plist`).

---

## 1. Prerequisites

| Tool | Requirement | Notes |
| --- | --- | --- |
| **macOS + Xcode** | Xcode with iOS 17.0+ SDK (`minimumSystemVersion: "17.0"` in `src-tauri/tauri.conf.json`) | Required for iOS archive (`xcodebuild`) and macOS `.app` bundling |
| **Rust** | `rustup` + `aarch64-apple-ios` target (`rustup target add aarch64-apple-ios`) | Workspace defined in `seraph-rs/Cargo.toml` |
| **Node.js** | Node `>= 20` (matching repository lockfiles) | Install dependencies via `npm ci` in `packages/pixel-ui` and `seraph-rs/apps/seraph-app` |
| **Tauri 2 CLI** | `@tauri-apps/cli` (`^2.2.0`, declared in `package.json`) | Invoked via `./node_modules/.bin/tauri` |
| **Python 3.12+** | `python3` | Runs `scripts/strip_push_entitlement.py` for plist merging and SideStore verification |

Install JS dependencies once before building:

```bash
cd packages/pixel-ui && npm ci
cd ../../seraph-rs/apps/seraph-app && npm ci
```

---

## 2. iOS Build & SideStore Free-Apple-ID Sideloading

Free Apple IDs cannot sign apps that request the Push Notifications entitlement (`aps-environment`). Seraph never uses APNs or any third-party push server; reminders use on-device `UNUserNotificationCenter` local notifications instead.

### Build `build/Seraph.ipa`

From `seraph-rs/apps/seraph-app/`:

```bash
./scripts/build_ios_sidestore_ipa.sh
```

What `scripts/build_ios_sidestore_ipa.sh` does:

1. Initializes `src-tauri/gen/apple` with `./node_modules/.bin/tauri ios init` if it does not yet exist.
2. Detects the generated `src-tauri/gen/apple/seraph-app_iOS` target directory (falling back to the first `*_iOS` directory) and merges `src-tauri/Info.ios.plist` (`NSCameraUsageDescription`, `NSMicrophoneUsageDescription`, `NSSpeechRecognitionUsageDescription`, `NSLocalNetworkUsageDescription`, `UIBackgroundModes: [audio]`, and the `seraph://` URL scheme) into its `Info.plist` using `scripts/strip_push_entitlement.py --merge-plist`.
3. Strips `aps-environment` from every `*.entitlements` file in that generated target directory using `scripts/strip_push_entitlement.py`.
4. Archives an unsigned Release `aarch64` build with `./node_modules/.bin/tauri ios build --no-sign --archive-only --ci --target aarch64` (which invokes `beforeBuildCommand` / `npm run build` and writes the `.xcarchive` under `src-tauri/gen/apple/build/`).
5. Re-strips `aps-environment` from any generated `*.entitlements` files and runs `scripts/strip_push_entitlement.py --verify-ios-app src-tauri/gen/apple/build/<scheme>.xcarchive/Products/Applications/Seraph.app` (where `<scheme>` matches the detected target directory, e.g., `seraph-app_iOS`; read-only verification of the archived `.app` bundle) to verify:
   - Required identity and permission keys (`CFBundleIdentifier`, `CFBundleExecutable`, `NSCameraUsageDescription`, `NSMicrophoneUsageDescription`, `NSSpeechRecognitionUsageDescription`) are present in `Info.plist`.
   - Zero `aps-environment` keys appear in any embedded `*.entitlements` or `*.xcent` file.
6. Packages `build/Seraph.ipa`.

### Install & Refresh with SideStore

1. Transfer `seraph-rs/apps/seraph-app/build/Seraph.ipa` to your iPhone (AirDrop, iCloud Drive, or Files).
2. Open **SideStore** on your iPhone, tap **+**, and select `Seraph.ipa` to sign and install it with your free Apple ID.
3. **7-Day Refresh & Tailscale VPN Banner Note:**
   - Free-Apple-ID signatures expire every **7 days** and require SideStore's local loopback VPN to refresh on-device.
   - iOS permits only one active personal VPN tunnel at a time, so activating SideStore's refresh VPN temporarily displaces **Tailscale**.
   - While Tailscale is displaced, `seraph-app` detects the non-Tailscale VPN state (`seraph_ios_probe_vpn_state` / `VpnConnectivityState.SidestoreRefreshSuspected`) and shows a visible Tailscale/SideStore VPN banner so you know to switch Tailscale back on after refreshing.

---

## 3. Pairing with Seraph over Tailscale HTTPS

See [Current App Guide — Seraph on iPhone](../../../docs/implementation/12-current-app-guide.md) for the full backend security contract.

1. Ensure your Seraph host is reachable over your tailnet at its Tailscale HTTPS address (`https://<host>.<tailnet>.ts.net`) with the **Coach** bundle active.
2. On your desktop or web cockpit opened at that `ts.net` address, open **Settings → Accounts → Coach on iPhone** and create a new pairing (`/api/nodes/pairings/coach-phone`, scope `coach.use`).
3. Scan the one-time QR code (`seraph://` pairing link) or enter the pairing code inside `seraph-app` on iPhone. The credential is stored in the iOS Keychain (`seraph_ios_keychain_*`).
4. **Trust boundary & scope:**
   - Phone requests send `X-Seraph-Coach-Pairing` + `Authorization: Bearer <credential>` over Tailscale HTTPS only, with no browser cookies and no `Origin` header.
   - Requests are restricted to the closed phone route allowlist (`PHONE_ALLOWED_ROUTES` in `backend/src/auth/coach_phone.py` — Coach journal/turns/check-ins, voice STT/TTS, and session listing/messages). Every other backend route refuses the phone credential fail-closed with `403 coach_phone_scope_forbidden`.
   - Phone pairings are independent of desktop cockpit sign-ins and end immediately when you click **Revoke** in **Settings → Accounts → Coach on iPhone** (`401 coach_phone_pairing_revoked`), revoke the operator identity, rotate the sign-in secret, or restore a workspace.
5. **Local notifications, dictation & Action Button:**
   - Reminders are scheduled locally on-device via `UNUserNotificationCenter` (`seraph_ios_schedule_local_reminder`) with zero external push servers.
   - Voice turns support on-device iOS speech recognition (`NSSpeechRecognitionUsageDescription`) and the `AppIntents` Action Button shortcut (`"Talk to Seraph"`).

---

## 4. macOS Desktop `.app` Build

From `seraph-rs/apps/seraph-app/`:

```bash
npm ci
./node_modules/.bin/tauri build
```

- `beforeBuildCommand` (`npm run build`) runs `tsc --noEmit && vite build` to populate `dist/`.
- Tauri 2 builds `src-tauri/` (including `macos-private-api` for the floating NSPanel HUD) and emits the macOS `.app` and `.dmg` bundles under `seraph-rs/target/release/bundle/`.
- For local development with hot reload against your managed local backend, run `./node_modules/.bin/tauri dev`.

---

## 5. Verification Notes

- **Automated checks (no physical device required):**
  - Entitlement stripping and plist merge/verification can be verified offline with `python3 scripts/strip_push_entitlement.py`.
  - Bridge and state logic tests live in `src/tauriBridge.test.ts`.
- **Operator-performed physical device checks:**
  - Live SideStore installation, 7-day signature refresh, Tailscale VPN banner observation, Action Button voice capture, and live `*.ts.net` pairing on a physical iPhone are **not** automated in CI and must be verified directly by the operator on hardware.
