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

None yet.

### Details

None yet.

## Highlights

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

### Fixes

None yet.

### Internal

None yet.

### Decisions

None yet.

## Boundaries and validation

Each linked PR carries its own focused validation and review.
