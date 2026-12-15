# Seraph Coach on iPhone

Keel's iPhone app, now a client of Seraph's Coach. It keeps the same screens:
**Today** (where you are, the exercise grid, the check-ins), **Chat** (your
Coach conversations), **Journal** (records and drafts) and **Settings**
(pairing and reminders). Type, or use iOS dictation on the keyboard: the app
has no microphone access and sends no audio.

## What it talks to, and what it doesn't

- **Only your Seraph, only over Tailscale.** The app stores one address, your
  Seraph's Tailscale HTTPS name (`https://<machine>.<tailnet>.ts.net`). It
  refuses plain HTTP, other hosts, ports and redirects, and it sends no
  cookies. Seraph accepts a phone request only from a Tailscale address,
  through its HTTPS ingress.
- **Only Coach.** The pairing allows a closed list of Coach requests (journal
  records and drafts, search, exercises, rhythm, check-ins, conversations).
  Every other Seraph route refuses it, and a desktop daemon's pairing never
  opens Coach. When Coach is off in Seraph, no phone request is answered.
- **Reminders are local.** Morning and evening check-ins, the one-hour
  follow-up and the midday nudge are scheduled on the phone with
  `expo-notifications`. There is no push server, no push token and no
  `aps-environment` entitlement. Reminder text is generic.
- **One check-in a day.** Answering a check-in on the phone records it in the
  same Coach journal the cockpit uses, so Seraph does not deliver that day's
  check-in in the cockpit or on the desktop, and the phone drops its own
  follow-up.
- **No analytics, no over-the-air updates, no other servers.**

The app's API types come from the cockpit's generated Coach contract
(`frontend/src/lib/coachApi.generated.ts`) through type-only imports, so keep
the whole Seraph repository checked out when you build.

## Develop

Node 24 (24.3 or later). From this directory:

```sh
npm ci
npm run typecheck   # tsc --noEmit, including the shared Coach contract
npm test            # jest-expo: the request client, pairing and reminder schedule
```

CI runs the same two commands in the `mobile-tests` job.

## Build the app on the Mac

### Prerequisites

- macOS with **Xcode** from the App Store. Open it once to accept the license
  and install the iOS platform.
- Xcode command-line tools: `xcode-select --install`.
- **Node 24** and **CocoaPods** (`brew install node cocoapods`).
- This repository cloned on the Mac.

You don't need a paid Apple Developer account. SideStore signs the app with
your free Apple ID.

### 1. Generate the iOS project

```sh
cd mobile
npm ci
EXPO_NO_TELEMETRY=1 npx expo prebuild -p ios --clean
```

This writes `ios/` from `app.json` and the config plugins, then runs
`pod install`. `ios/` is generated and git-ignored. Run it again after
changing `app.json` or adding a native package.

Check that the push entitlement isn't there; a free Apple ID can't sign an
app that has it:

```sh
grep -c aps-environment ios/SeraphCoach/SeraphCoach.entitlements   # must print 0
```

`enableRemoteNotifications: false` on the `expo-notifications` plugin and the
local plugin `plugins/withoutPushEntitlement.js` keep it out.

### 2. Build an unsigned `.ipa`

```sh
xcodebuild \
  -workspace ios/SeraphCoach.xcworkspace \
  -scheme SeraphCoach \
  -configuration Release \
  -sdk iphoneos \
  -destination 'generic/platform=iOS' \
  -archivePath build/SeraphCoach.xcarchive \
  CODE_SIGNING_ALLOWED=NO CODE_SIGNING_REQUIRED=NO CODE_SIGN_IDENTITY="" \
  archive

rm -rf build/Payload build/SeraphCoach.ipa
mkdir -p build/Payload
cp -R build/SeraphCoach.xcarchive/Products/Applications/SeraphCoach.app build/Payload/
(cd build && zip -qry SeraphCoach.ipa Payload)
ls -lh build/SeraphCoach.ipa
```

The Release build bundles the JavaScript, so the app runs without a dev
server. Send `build/SeraphCoach.ipa` to the iPhone with AirDrop, the Files
app or iCloud Drive.

If you have a development team in Xcode, you can instead open
`ios/SeraphCoach.xcworkspace`, select the iPhone and press Run.

## Install it with SideStore

1. Install SideStore on the iPhone by following
   [its installation guide](https://docs.sidestore.io/docs/installation/install).
2. In SideStore, open **My Apps**, tap **+** and choose `SeraphCoach.ipa`.
3. SideStore refreshes the free-account signature every 7 days. Refreshing
   uses SideStore's own local VPN; afterwards, switch back to Tailscale
   (iOS runs one VPN at a time).

To update, build a new `.ipa` and install it the same way; the pairing stays
in the Keychain.

## Pair the iPhone with Seraph

1. In Seraph, turn on the Coach bundle and run Seraph behind its Tailscale
   HTTPS ingress, with that `ts.net` name in the allowed hosts and origins.
2. Open the cockpit at that `https://….ts.net` address (pairing is only
   offered there), sign in, and go to **Settings → Accounts → Coach on iPhone → Pair an
   iPhone**. Seraph shows a one-time code. Treat it like a password.
3. On the iPhone, with Tailscale on, open **Seraph Coach → Settings**, paste
   the code and tap **Pair iPhone**. The app checks the code against Seraph
   before saving it in the device-only Keychain.
4. To cut the phone off, select **Revoke** next to it in Seraph Settings. The
   phone's next request is refused, and the app tells you it is no longer
   paired. **Forget pairing on this iPhone** only removes the code from the
   phone.

The pairing does not depend on your browser login. Signing out of Seraph on
your computer, or the login timing out, leaves the phone paired, and you can
revoke it from any later login (also while Coach is off). The pairing ends only
when:

- you revoke it in **Settings → Accounts → Coach on iPhone**;
- your Seraph operator identity is revoked;
- the sign-in secret Seraph is configured with changes;
- a workspace restore invalidates the phone's stored credential.

The app then tells you why and asks you to pair again. Seraph records each
pairing and each revocation in its audit log.
