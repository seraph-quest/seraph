---
slug: /release-next
title: Seraph Next Release Notes (Draft)
---

# Seraph Next Release Notes (Draft)

These notes collect changes merged to `develop` after v2026.12.1. The release
that ships them renames this page to its dated release-notes page and adds the
rest of its changes.

## Upgrade notes

- **`SCHEDULER_ENABLED` is removed** ([#1337](https://github.com/seraph-quest/seraph/issues/1337)).
  It was deprecated in v2026.12.1. Its replacement is the patch row
  `seraph.scheduler.v1#enabled` in `<workspace>/composition.patch.json`. The
  environment value is no longer read, but an install that still sets it is
  never changed silently:
  - set to `true` (the default), or set to any value a patch row covers: it is
    ignored, and each boot logs a warning and writes one
    `composition_env_flag_ignored` audit event;
  - set to `false` with no patch row: boot refuses with `env_flag_retired`. The
    logged fix names the row `seraph.scheduler.v1#enabled` to add with the value
    you set. To keep the scheduler off, add
    `{"id": "seraph.scheduler.v1#enabled", "value": false}` to
    `<workspace>/composition.patch.json` (or delete `SCHEDULER_ENABLED` from the
    environment file to turn it back on), then restart. A new patch file needs
    the whole document:
    `{"schema": "seraph-composition-patch.v1", "rows": [<the row>]}`.
- **Four more composition flags are deprecated**:
  `USE_DELEGATION` ([#1338](https://github.com/seraph-quest/seraph/issues/1338)),
  `SCREENSHOT_FOLDER_INGEST_ENABLED` ([#1339](https://github.com/seraph-quest/seraph/issues/1339)),
  `SCREENSHOT_OBSERVATION_DIGEST_ENABLED` ([#1340](https://github.com/seraph-quest/seraph/issues/1340))
  and `END_OF_DAY_REPORT_ENABLED` ([#1341](https://github.com/seraph-quest/seraph/issues/1341)).
  Their values are still honoured. Each boot that sets one logs a warning and
  writes one `composition_env_flag_deprecated` audit event. Move each to its
  patch row (`seraph.delegation.v1#enabled`,
  `seraph.scheduler.v1#screenshot_folder_ingest`,
  `seraph.scheduler.v1#screenshot_observation_digest`,
  `seraph.scheduler.v1#end_of_day_report`); the three screenshot and report
  rows are disable-only. The env examples no longer set
  `SCREENSHOT_FOLDER_INGEST_ENABLED` or `END_OF_DAY_REPORT_ENABLED`; both
  defaults stay on. They can be removed no earlier than the release after this
  one.
- **Disconnecting Gmail or Calendar now deletes what its reads stored.** Before,
  the encrypted results of ordinary Gmail reads and of Gmail and Calendar sync
  stayed on disk after a disconnect. They are now deleted with it, and the first
  start after the upgrade deletes those left by earlier disconnects. If a file
  cannot be deleted, the account is still disconnected and Settings → Permissions
  shows how many results remain, with a button to try again. Backups taken
  earlier still contain them. Scripts: the two disconnect answers have a new
  `stored_results` field. Both disconnect requests and the startup cleanup also
  work in a management-only start.
- **Native production install: fixes from its first end-to-end run**
  ([#1138](https://github.com/seraph-quest/seraph/issues/1138)).
  - `./manage.sh -e prod host up` no longer waits forever when
    `OPERATOR_AUTH_ALLOWED_HOSTS` lists only your public host name.
  - The production `identity`, `backup`, `restore` and `rollback` commands use
    the checkout's own Python when it has one, so an old `python3` on `PATH` no
    longer stops them.
  - A new production install can be backed up straight away. Before, `backup`
    was refused until files written only on first use (notes, plans, reports,
    starter packs, model and screen settings) existed. Older archives still
    restore. Take a new backup after setting up inference: `restore` and
    `rollback` refuse a copy from before that.
  - `backup` now includes the last writes of a backend that was killed. They
    were only in SQLite's write-ahead log, which no archive contains, so such a
    backup silently missed them. **If you made a production backup after a crash
    or `host down --force`, make a new one.**
  - Restores can follow each other: before, the third one in a row was refused.
    A restore no longer deletes older backup archives, so remove old ones
    yourself when you need the space.
  - An install that has built its memory index can be backed up and restored.
    Before, `backup` or `restore` was refused. The index is not in the archive:
    after a restore, recall is lexical until you start a re-index
    (Diagnostics, NEAR slots).
    Copies kept for rolling back an extension update are not archived either.
  - Backups include `composition.patch.json`; before, they were refused while it
    existed. A refused backup now says what stopped it.
  - Known limit, unchanged: `restore` needs the install's own readable
    `seraph.db`, so a backup archive alone does not cover a lost disk or a new
    machine. The refusal and the app guide now say so.
  - An install with `VAULT_ENCRYPTION_KEY` in `.env.prod`, and one that has only
    started management-only, can be backed up. Files in `tmp` and `cache` no
    longer count towards the limits of a backup.
  - A backup is no longer refused after you turn off a skill or workflow, write a
    project watch view, change an extension, or run a browser task or repository
    repair. Each left a file in the workspace that `backup` did not know.
  - `backup` checks the finished archive as `restore` does. Before, an archive with
    two names that differ only in capital letters was made but could not be
    restored; `backup` now refuses and names the file. A workspace with a read-only
    folder restores.
  - A backup can be restored after more inference was used. Before, `restore`
    was refused as soon as one more request had been recorded. The spending
    record stays the current one.
  - `host preflight`, `host up` and `host run` print the `chown` command to run
    when the Docker backend left files that belong to another user.
  - A restore or rollback that fails or is interrupted before it moves anything
    keeps your current model settings. Consent for the provider is revoked, so
    give it again in Settings.
  - New: `./manage.sh -e prod recover --confirm` finishes a restore or rollback
    that was interrupted while it moved the workspace. Until then Seraph does
    not start, so it cannot start empty.
  - `host down` no longer stops an unrelated process that got the PID of an
    earlier screen daemon or MCP proxy.
  - The preflight refuses an allowed origin that no browser would send, such as
    one with capital letters or `:443`; sign-in never worked with those.
  - `host up` succeeds only when the process it started answers, refuses a
    second start or a build during a start, and needs `lsof` and `curl`. The launcher
    no longer passes secrets as process arguments, which other local users
    could read.
  - Production no longer serves `/docs`, `/redoc` and `/openapi.json`, which
    needed no sign-in.
  - Put `OPERATOR_AUTH_SECRET_HASH` in single quotes in `.env.prod`. It contains
    `$`, and without quotes the preflight refuses it. `env.prod.example` now
    has the quotes.
  - The printed systemd unit uses `KillMode=mixed`, so a stop lets the server
    shut down in order. If you saved the unit earlier, print it again with
    `./manage.sh -e prod host unit`.
- **Without the Cordis runtime, Seraph starts management-only**
  ([#1210](https://github.com/seraph-quest/seraph/issues/1210)). When
  `./manage.sh -e dev local up` or `./manage.sh -e prod host up|run` finds no
  supported Node or no built `runtime/cordis` package, only sign-in, status,
  settings and the vault work. Goals, the board and other pages that used to open
  without Node now answer 503, and domains rolled back to the legacy owner do not
  run. The launcher and the cockpit show the fix. Owner rows are not changed,
  and the retention jobs still delete expired data.
  See the [guide section](./12-current-app-guide.md#management-only-start-1210).
- **A small Node process now starts and supervises the backend**
  ([#1210](https://github.com/seraph-quest/seraph/issues/1210)). This applies to
  `local up`, `host up|run` and both Compose files. Commands are unchanged.
  - The Node process sees only `LANG` and `TZ`; on Linux the backend's own
    environment can no longer be read by your other processes.
  - **Development: your shell's variables no longer reach the backend.** Put every
    setting Seraph should see, such as a proxy address, in `.env.dev`. The guide
    lists the few names that still pass.
  - Development now holds the workspace lock that production already held. A second
    backend on the same workspace is refused.
  - The development container no longer reloads on code changes. Run
    `./manage.sh -e dev restart backend-dev`.
  - Rebuild the Docker images. If you run the image without our Compose files,
    start it with an init (`docker run --init`).
  - `docker stop` now gives the backend up to 90 seconds to finish saving.
  - The `headless` profile no longer loads the cockpit and screen-observer plugins
    in the Cordis process.

  See the [guide section](./12-current-app-guide.md#managed-entry-1210).
- **GitHub and Forgejo consents no longer expire, and must be given once more**
  ([#1400](https://github.com/seraph-quest/seraph/issues/1400)). A consent given
  before this release had a time limit, so it is not extended silently: give it
  again in Settings. A new one lasts until you revoke it, the connection changes
  or your login ends.
  Scripts must stop sending `duration_seconds` with a consent request; it is
  refused. Two other timers are gone with it:
  - the stored, encrypted results of Gmail reads made through the plugin runtime
    used to be deleted after 24 hours. They now stay until you revoke the read
    consent, disconnect Gmail or the login ends (a local no-login setup has no
    such end), so revoke or disconnect to remove them;
  - a secret reference used to end after an hour. It now ends when the stored
    secret changes, the conversation is deleted or the login ends.
- **Repository repair consent names the model**
  ([#1195](https://github.com/seraph-quest/seraph/issues/1195)). The source
  preview now shows the NEAR model and what NEAR can read before you allow a
  packet. Scripts that post a single-shot `code-egress-consent` must send
  `expected_model_id`, the preview's `effective_model_id`; without it the request
  is refused and nothing is sent.
- **Ordinary proactive messages are delivered again**
  ([#1361](https://github.com/seraph-quest/seraph/issues/1361)). Seraph was
  holding back unscheduled messages of normal urgency, because it treated goals
  it leaves out on purpose as a fault. They are now delivered under your usual
  interruption mode, attention budget and quiet states, so you may see more of
  them. A calendar that cannot be read no longer holds them back either.
- **Changed modes apply from the next chat turn, and the strategist sees your goals.**
  A change to the approval, interruption, tool, MCP or capture mode could be
  missed by a login that already had its own observer context, or lost when it
  was made during a context refresh. Chat could then keep running without
  approvals after you turned them on. A turn that is already running keeps the
  modes it started with. The scheduled strategist, which decides on
  proactive messages, was refused your active goals by mistake; it now reads them.
- **Unreadable settings no longer loosen your modes.** If Seraph could not read
  your saved settings when it started, it ran with the defaults: all tools and
  full MCP access. It now uses the strictest modes instead (safe tools, MCP off,
  approval for risky actions, focus, no periodic screenshots) and says why in
  Settings, and in the status bar for tools and approvals. Your saved modes come back by themselves as soon as the
  settings can be read, unless you changed them meanwhile. A new install keeps the
  normal defaults.
- **Focus mode also holds queued messages.** Messages queued during a meeting
  were sent when it ended even in focus mode. They now wait until focus ends, you
  are free and a cockpit or the desktop daemon is connected. Messages still
  waiting at a restart go out the same way. They do not expire while focus holds them: their
  24 hours start again when focus ends.
- **Held messages no longer go out while you are away.** After 30 idle minutes
  Seraph switched back and forth between "away" and "free", so held messages could
  be sent at night. You now stay away until you write in the cockpit, decide
  an approval, change a goal or a mode there, or use the computer the desktop daemon
  runs on. A restart, the end of a calendar event or a Telegram message does not count
  as coming back. Held messages do not expire while you are away or in a meeting.
  The daemon now also reports that you are there when you stay in one window or return
  to it. **Restart the daemon after the update to get this.** Scheduled messages, the
  strategist's own suggestions, urgent messages and those for which Seraph has learned
  that you prefer desktop notifications are not held: they can still arrive at any time.
- **Held calendar alerts now reach the cockpit.** Messages of Seraph's own checks that
  were held could only go out through the desktop daemon. Held goal states no longer
  show up as empty lines.

## Decisions

- **Run model slots on your own server** ([ADR-040](./decisions/040-operator-own-model-server.md), [#1452](https://github.com/seraph-quest/seraph/issues/1452)).
  Each of the text, vision and embedding slots will be able to use either NEAR
  AI or your own OpenAI-compatible server, chosen in Settings → Model. This
  release records the decision only; the feature is Planned and nothing
  changes until it ships. NEAR stays the default and nothing is turned on.

## Fixes

- **Local no-login mode accepts a listed `*.localhost` name.** Reaching the
  cockpit as `http://seraph.localhost` through a local reverse proxy was refused
  with `403 origin_forbidden`, even when the name was listed. A well-formed
  `.localhost` name (RFC 6761) now counts as loopback for the no-login Host and
  Origin checks, but only when it is listed exactly: the host in
  `OPERATOR_AUTH_ALLOWED_HOSTS` and the origin in
  `OPERATOR_AUTH_ALLOWED_ORIGINS` (the WebSocket needs both). Defaults are
  unchanged and nothing is wildcarded; lookalikes such as `localhost.evil.com`
  stay refused.
- **Chat works again when `node` on PATH is a version-manager shim.** An asdf,
  mise, nodenv or volta shim cannot run in the closed environment of the Cordis
  checks and the managed Node entry, so Seraph started management-only with the
  unhelpful reason `node_unavailable`. When `CORDIS_NODE_PATH` is not set,
  `manage.sh` now asks the version manager (for example `asdf which node`) for
  the real Node in your shell and uses it; that Node still gets every usual
  check. A shim that cannot be resolved is never run and is reported as
  `node_is_version_manager_shim`, with the fix: set `CORDIS_NODE_PATH` to the
  real binary. A Node that bundles an npm other than the exact reviewed 11.8.0
  is reported as `npm_version_mismatch` with the version found and the fix
  (Node 24.13.1 bundles npm 11.8.0). On a very busy machine, an npm check or a
  Cordis build that outlives its bound is reported as `npm_check_timed_out` or
  `build_timed_out` with the fix "rerun when the machine is less busy", instead
  of `unreviewed_runtime_path` or a bare `build_failed`. The npm version check
  now has the same liveness bound as the Node check (120 s, not 2 s): on a
  normal Mac its first run already took about 1.6 s. A chat message refused because the Cordis
  runtime is not available now says so, with an Open Settings link to the fix,
  instead of "Message delivery failed".

- **The Docker backend no longer fails audio documentary cleanup at start.** The
  image's SQLite (3.40.1) has no `octet_length` function, so the cleanup logged
  a traceback at every start and the audio credential read from the vault
  failed. Both now count bytes with an expression SQLite 3.40.1 supports, with
  the same results. Backend tests now refuse SQL functions newer than 3.40.1.
- **A chat message sent twice at the same moment is answered once**
  ([#1137](https://github.com/seraph-quest/seraph/issues/1137)). On the Cordis
  loop, a duplicate could take the message from the original request, so neither
  was answered. The duplicate is now refused and the original runs.
- **Blocked mail and meeting drafts show the exact fix**
  ([#1144](https://github.com/seraph-quest/seraph/issues/1144)). The Board card
  names what to do. Retry works on a blocked mail draft: before, the server
  refused it, and the first attempt's run would have blocked the second. A
  procedure run stopped by a refused meeting draft ends at once, and its card says
  to start a new run. Settings shows whether drafts run on Cordis or the
  legacy path. Drafts and scheduled guardian work now refuse to run on a Cordis
  build that boot did not record.
- **Selected-meeting procedures start again**
  ([#1144](https://github.com/seraph-quest/seraph/issues/1144)). Their stored
  parameters held two empty fields that the dispatcher then rejected, so no such
  run could start.
- **Meeting preparation cards run from the Board.** A card made with the
  meeting-preparation form was always blocked, and Retry was refused. The Board
  now runs it after checking the calendar connection, consent and selected event.
  Cards proposed by a calendar schedule now wait in Triage until you move them to
  Todo.
- **A stopped run no longer holds its Goal.** The Board shows Retry only where
  the server accepts it. Where no retry is left on a mail draft, a meeting
  preparation or a procedure run, the card offers **Close this run**, which makes
  room for a new one.
- **A routine publication based on an old card says so.** It reported a server
  error instead of asking you to refresh.
- **An old repair consent that names no exact NEAR request says so**
  ([#1195](https://github.com/seraph-quest/seraph/issues/1195)), and says to
  create a new repair task, instead of reporting a key conflict.
- **Unavailable secret redaction is logged with its cause**
  ([#1128](https://github.com/seraph-quest/seraph/issues/1128)): the secret rows
  could not be read, no usable vault key was found, or a secret did not decrypt.
  The text is still withheld, as before.
