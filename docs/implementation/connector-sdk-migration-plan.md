---
slug: /connector-sdk-migration-plan
title: Connector SDK Migration Plan
---

# Connector SDK Migration Plan

**Status:** Planned. Gmail, Calendar, GitHub and Forgejo are not on the
connector SDK yet. This page is the written migration plan that
[#1309](https://github.com/seraph-quest/seraph/issues/1309) accepts in place of
the migration itself. The operator approved it with the #1309 design on
2026-12-03.
**Scope:** moving the existing Gmail, Calendar, GitHub and Forgejo connectors
onto `seraph.connectors.v1` without changing anything the operator sees.

## Rule: wrap, do not rewrite

Each existing connector gets a manifest and a provider class whose methods call
the existing owner functions. Tables, consents, ledgers, routes, deep links and
copy stay as they are. The operator re-consents to nothing and reconnects
nothing.

One gate per call: a call that comes through a journey (mail reply, meeting
prep, GitHub follow-through) is admitted by that journey's seam
(`seraph.mail.v1`, `seraph.calendar.v1`, `seraph.github.v1`), as today. A call
that comes straight to the SDK is admitted by `seraph.connectors.v1`. In both
cases the SDK's authority checks (connection, grant, manifest digest) also run;
those are authority checks, not a second seam gate.

## Mapping

| Connector | Manifest | Auth | Capabilities | Stays exactly as is |
| --- | --- | --- | --- | --- |
| Gmail | `gmail.json` | `oauth2_imported` (readonly + identity, and send) | `mail.labels.list`, `mail.messages.read`, `mail.sync`, `mail.reply.draft`, `mail.reply.send` (send, exact), `mail.sent.observe` (readback) | `GoogleServiceConnection`, `MailReadConsent`, reply profiles, `mail_reply_send.claim_intent`, every `/api/capabilities/mail/*` route, the mail seam |
| Calendar | `google_calendar.json` | `oauth2_imported` | `calendar.events.read`, `calendar.sync`, `calendar.event.reschedule` (write, exact), `calendar.event.observe` (readback) | `GoogleServiceConnection`, `CalendarReadConsent`, `CalendarRescheduleConsent`, `calendar_reschedule.claim_intent`, every route, the calendar seam |
| GitHub | `github.json` | `local_cli` for activity (the operator's own `gh` login, never in the vault); `api_token` (vault) for source and follow-through | `github.activity.read`, `github.issues.read`, `github.issue.create` and `github.comment.create` (send, exact), `github.issue.observe` (readback) | `github_activity`, `project_source`, `github_followthrough`, `GitHubFollowthroughConnection`, the GitHub seam; repository publication stays with `seraph.repository.v1` |
| Forgejo | `forgejo.json` | `password_session` (vault: credential and session) | `forgejo.issue.read`, `forgejo.issue.title.write` (write, exact), `forgejo.issue.observe` (readback) | `ForgejoConnection`, the browser-driven form runtime under `seraph.browser.v1`, its jobs and receipts |
| Telegram | none | n/a | n/a | Stays a paired channel in `seraph-channels`; its Accounts card reuses the card component |

## Steps

| Step | What moves | What stays | Proof that nothing changed |
| --- | --- | --- | --- |
| M1 | Manifests for Gmail, Calendar, GitHub and Forgejo, listed in `CONNECTOR_PROVIDERS` and the `providers` config, enabled by default (design question 12). They show in the composition dump. | All runtime code. | Route snapshot test: every existing mail, calendar, GitHub and Forgejo route answers byte-for-byte the same for the same fake inputs. |
| M2 | `ConnectionDirectory` also projects the existing connection rows (and the GitHub activity source) into one list of connector, connection, account label, state and revision. | The rows themselves. | Projection test over seeded rows; vault key columns never appear. |
| M3 | Gmail and Calendar provider wrappers: `read` calls the existing Gmail controls and `read_consented_events`; `send` calls the existing mail reply and calendar reschedule runtimes. Existing consents are read as grants through an adapter. The bound adapters (`connections.invokeBoundAdapter`) call through the wrapper. | The send-once intents, the seams, the consent tables. | `test_mail_seam_1333.py`, `test_calendar_seam_1334.py` and `test_calendar_manual_vertical.py` pass unchanged, plus a test that the wrapper path and the direct path make the same fake-transport calls. |
| M4 | GitHub provider wrapper, the same way. | The `gh` reader, the follow-through ledger, the GitHub seam. | `test_github_seam_1335.py` unchanged; same-calls test. |
| M5 | Forgejo provider wrapper (manifest, connection projection, read and write through the existing browser runtime). | The browser runtime and its receipts. | The Forgejo tests unchanged; same-calls test. |

M1 needs only the manifest schema and validator. M2 needs the connection
directory. M3 to M5 need read grants and the send path. All of these are on
`develop`, so every step can start now. One pull request per connector after
M1.

The time windows the design listed (Forgejo's read-consent expiry, the GitHub
follow-through consent expiry, the bound-adapter result purge and the
secret-ref TTL) were removed by
[#1400](https://github.com/seraph-quest/seraph/issues/1400). The migration
adds none, and SDK grants have no expiry.

Moving Gmail or Calendar data into `ConnectorConnection` is not proposed: the
generic tables are the path for new connectors only.

The work is tracked in [#1553](https://github.com/seraph-quest/seraph/issues/1553).
Every step uses deterministic tests only: fakes for every external system, no
network, no live provider and no model call.
