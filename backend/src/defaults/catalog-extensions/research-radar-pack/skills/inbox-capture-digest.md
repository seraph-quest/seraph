---
name: inbox-capture-digest
description: Deduplicate and digest operator-captured links, notes, and forwards into daily research dossier entries
requires:
  tools: [write_file]
user_invocable: true
---

Use this skill when compiling captured signals from manual entries, selected text, browser clips, or Telegram forwards.

## Process

1. Read bounded recent `inbox_capture` entries from workspace signal storage.
2. Deduplicate entries by `capture_id` so previously digested items are skipped deterministically.
3. Group new captures by tag and source, preserving `no_learning` flags and source URLs.
4. Emit a concise push summary and low-risk local draft or bounded note append action cards.
