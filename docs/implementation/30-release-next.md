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

- The **Native** card in Settings → Accounts is now called **Desktop**, and
  links and labels that pointed to "Settings → Accounts → Native" now say
  Desktop. Its controls are under the card's **Details**. Delivery routing
  now says "via desktop notification", and when the desktop helper is
  switched off the card says "The desktop link is turned off
  (DAEMON_ENABLED=false)."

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
- **Settings → Automation is one short list too**
  ([#1280](https://github.com/seraph-quest/seraph/issues/1280)). Workflows,
  Goal watches (the old Guardian section), Repo sandbox, Agent network,
  Screenshot folder, Background jobs and Reports each show one line saying how
  they are, such as "Blocked: not verified yet." or "On. 15 images, 3 waiting
  for analysis.", and at most one button, which either opens the closed
  **Details** (**New watch**, **Choose folder**) or reads the status again
  (**Check sandbox**, **Try again**); no card button saves anything.
  Workflows and background jobs keep their on/off switches on top, and goal
  watches list when each runs next. Everything else is unchanged under
  **Details**. When a later read fails, a card keeps its last line, turns
  amber and offers **Try again**.
- **Settings → Extensions is three short cards**
  ([#1280](https://github.com/seraph-quest/seraph/issues/1280)). Skills, Find
  more (the old Discover list) and MCP servers each show one line, such as
  "3 skills, 2 on." or "No MCP servers yet.". Skills and MCP servers keep
  their on/off switches on top, and Find more keeps its install button on each
  row. **Add server** opens the new-server form under **Details**, where
  **Save server** adds it; tool lists, requirements, and the test, token and
  remove buttons are under **Details** too. When a later read fails, a card
  keeps its last line, turns amber and offers **Try again**.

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

- **The text slot can run on your own server (backend only)** ([ADR-040](./decisions/040-operator-own-model-server.md), [#1467](https://github.com/seraph-quest/seraph/pull/1467), [#1452](https://github.com/seraph-quest/seraph/issues/1452)).
  The settings API can check your OpenAI-compatible server (on your network or
  Tailscale only), list its models, and send chat, reports, agent tool turns
  and the Work verticals to the chosen model, at no charge in the ledger. If
  the server is down or its address changes, the request fails; Seraph never
  falls back to NEAR. NEAR stays the default and nothing is turned on. The
  Settings → Model controls follow in the next change.

### Fixes

- **Mail: a Verify or Refresh labels result no longer gets replaced right after
  you open the card** ([#1280](https://github.com/seraph-quest/seraph/issues/1280)).
  Opening the Mail card, or switching to another connection, reads that
  connection's saved labels in the background. If that read finished after you
  had pressed **Verify** or **Refresh labels**, its "Cached labels loaded" line
  replaced your result, and after **Refresh labels** its older label list
  replaced the fresh one. That background read now leaves your result alone.

### Internal

None yet.

### Decisions

None yet.

## Boundaries and validation

Each linked PR carries its own focused validation and review.
