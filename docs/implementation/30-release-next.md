---
slug: /release-next
title: Seraph Next Release Notes (Draft)
---

# Seraph Next Release Notes (Draft)

These notes collect changes merged to `develop` after v2026.12.2. The release
that ships them renames this page to its dated release-notes page and adds the
rest of its changes.

## Upgrade notes

### What you must do

None yet.

### What you will notice

- **Seraph starts only through `manage.sh` or Compose**
  ([#1211](https://github.com/seraph-quest/seraph/issues/1211)). Loading the
  application no longer starts anything. A backend run by hand, such as
  `uvicorn src.app:create_app --factory`, starts no service, takes no workspace
  lock and answers every request with 503 `application_not_composed`; its log
  says to start Seraph with `./manage.sh -e dev local up`,
  `./manage.sh -e prod host up` or Compose. The old `backend/main.py` entry is
  removed. The management-only start now runs
  `python -m src.runtime_plugins.management_serving` instead of `uvicorn`; a
  process list or script that looked for the `uvicorn` command line of a
  management-only backend needs that name. With the `headless` profile the Home
  read model no longer starts. Saved observer, tool and approval modes still load
  in every profile.
- The **Native** card in Settings → Accounts is now called **Desktop**, and
  links and labels that pointed to "Settings → Accounts → Native" now say
  Desktop. Its controls are under the card's **Details**.

### Details

None yet.

## Highlights

- **Settings → Accounts is one short list**
  ([#1280](https://github.com/seraph-quest/seraph/issues/1280)). Each account
  shows its name, one line saying how it is, and at most one button, such as
  **Pair Telegram**, **Connect Gmail** or **Choose repository**. The forms,
  consent text and history are unchanged under a closed **Details**. No card
  button saves anything or gives consent. When a later read fails, Calendar,
  Mail and Desktop turn amber and say they show the last state seen; when a
  read or action fails on GitHub, Forgejo or Moltbook, the card turns amber and
  says it may be out of date; on those three, a card that is already red stays
  red and gets the same note. A link to a card opens its Details.

- **`run_command` now works on macOS** ([#1129](https://github.com/seraph-quest/seraph/issues/1129)).
  It was blocked on macOS (`platform_unsupported`). It now runs under a
  Seatbelt (`sandbox-exec`) profile with the same workspace rules as on
  Linux. Host files outside the workspace and the command runtime cannot be
  read (a command can still see the top-level folder names and test whether a
  path it guesses exists, such as a file in your home folder, but not read
  it), and commands cannot list or inspect other processes. Commands have no IP network: no internet,
  no connection to Seraph or other local services, and no servers (only Unix
  sockets inside the workspace and the command's own folder work).
  Every process a command starts is stopped when it ends, even one that
  leaves its process group or keeps forking. Commands have no memory limit
  on macOS, and `/tmp` is not available (use `$TMPDIR`). `start_process` is
  still refused on macOS, now with
  `process_isolation_unavailable:macos_listeners_not_supported`, because the
  macOS sandbox cannot keep a server's port on this computer only. If the
  sandbox cannot be applied, `run_command` returns
  `process_isolation_unavailable:<reason>`; there is no unsandboxed fallback.

- **The text slot can run on your own server** ([ADR-040](./decisions/040-operator-own-model-server.md), [#1467](https://github.com/seraph-quest/seraph/pull/1467), [#1452](https://github.com/seraph-quest/seraph/issues/1452)).
  The settings API can check your OpenAI-compatible server (on your network or
  Tailscale only), list its models, and send chat, reports, agent tool turns
  and the Work verticals to the chosen model, at no charge in the ledger. If
  the server is down or its address changes, the request fails; Seraph never
  falls back to NEAR. NEAR stays the default and nothing is turned on.
- **Settings → Model: choose where text runs** ([ADR-040](./decisions/040-operator-own-model-server.md), [#1480](https://github.com/seraph-quest/seraph/pull/1480), [#1452](https://github.com/seraph-quest/seraph/issues/1452)).
  "Where models run" offers NEAR AI or your own server for text (screenshots
  and memory search: coming soon). Enter the server's address and an optional
  key, check it to list its models (models that are not loaded yet included),
  pick one, set limits and a timeout of up to 600 s, and allow it under a
  plain label that says whether text goes unencrypted or over HTTPS to your
  host. Test sends one fixed request on your click. The Model card shows when
  chat runs on your own server, and why it is blocked when it is not.

### Fixes

None yet.

### Internal

None yet.

### Decisions

None yet.

## Boundaries and validation

Each linked PR carries its own focused validation and review.
