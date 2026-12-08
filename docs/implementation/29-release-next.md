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
- **Without the Cordis runtime, Seraph starts management-only**
  ([#1210](https://github.com/seraph-quest/seraph/issues/1210)). When
  `./manage.sh -e dev local up` or `./manage.sh -e prod host up|run` finds no
  supported Node or no built `runtime/cordis` package, only sign-in, status,
  settings and the vault work. Goals, the board and other pages that used to open
  without Node now answer 503, and domains rolled back to the legacy owner do not
  run. The launcher and the cockpit show the fix. Owner rows are not changed,
  and the retention jobs still delete expired data.
  See the [guide section](./12-current-app-guide.md#management-only-start-1210).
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

## Fixes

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
