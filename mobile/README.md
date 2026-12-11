# Seraph Coach on iPhone

The Keel phone client now uses the configured Seraph Coach over Tailscale. It keeps Today, the exercise grid, journal, conversations, and local reminders. Use the iOS keyboard or iOS dictation to enter text.

## Pair an iPhone

1. Turn on the Coach bundle in Seraph and start Seraph behind its Tailscale HTTPS ingress. Open the cockpit at its configured `https://device.tailnet.ts.net` address.
2. In **Settings → Accounts → Coach on iPhone**, create a pairing. Copy the complete code into **Settings** in the iPhone app. Treat the code like a password.
3. Keep Tailscale connected on the phone. Coach requests use the single exact address in the selected code. The app refuses redirects, HTTP, alternate hosts, and browser cookies. The server requires its normal trusted ingress and a Tailscale peer.
4. To remove an iPhone's access, select **Revoke** in Seraph Settings. If the root login has ended, sign in and create a fresh pairing.

The phone stores the pairing in its device-only Keychain. It sends its requests only to Coach. Notifications run on the phone and display generic reminder text. The bundle has no push entitlement, OTA updates, microphone access, analytics, or external upload destinations. A phone answer is recorded by the same Coach journal check-in writer used by the cockpit, and cancels today's local follow-up.

## Build and install

Use a Mac with Xcode and its iOS SDK, CocoaPods, and Node 24.3 or later on Node 24. From this directory:

```sh
npm ci
npm run typecheck
npm test -- --runInBand
EXPO_NO_TELEMETRY=1 npx expo prebuild -p ios
```

Open the generated `ios/SeraphCoach.xcworkspace` in Xcode. Select the app scheme and the connected iPhone. With an Apple development team selected under **Signing & Capabilities**, build and run. The local Keychain module requires this native build.

For SideStore, create a Release archive in Xcode from the same workspace and scheme with code signing disabled, or run:

```sh
xcodebuild -workspace ios/SeraphCoach.xcworkspace -scheme SeraphCoach \
  -configuration Release -destination 'generic/platform=iOS' \
  -archivePath build/SeraphCoach.xcarchive CODE_SIGNING_ALLOWED=NO archive
mkdir -p build/Payload
cp -R build/SeraphCoach.xcarchive/Products/Applications/SeraphCoach.app build/Payload/
(cd build && zip -qry SeraphCoach.ipa Payload)
```

Follow the [SideStore installation instructions](https://docs.sidestore.io/docs/installation/install) on the iPhone. In SideStore open **My Apps**, select **+**, and choose the IPA. After installation or refresh, switch from SideStore's local VPN back to Tailscale.

## Device acceptance

Use an isolated Seraph workspace and a test iPhone. Verify the four tabs, send a text turn against the supported test transport, mark a supported exercise, and answer a check-in. Confirm that the cockpit sees the answer and suppresses its corresponding notification. Revoke the pairing and verify a plain refusal when reloading the phone journal. Record screenshots with test data only.
