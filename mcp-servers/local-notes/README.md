# Local Notes / Obsidian MCP Server (`mcp-servers/local-notes`)

Optional, **disabled-by-default** (`enabled: false`, `location: edge`) pure-stdlib JSON-RPC 2.0 stdio MCP server for local Markdown/Obsidian vaults.

## Security Guarantees
- Pinned strictly to `SERAPH_NOTES_ROOT` (fails closed if unset or symlink).
- Rejects `..` traversal, absolute paths, control characters, symlinks (`O_NOFOLLOW`), and non-`.md`/`.markdown`/`.txt` extensions.
- Bounded 256 KiB reads and 16 KiB appends; skips hidden directories (`.obsidian`, `.git`).
- `notes_append_note` requires strict `confirmed: true` boolean after Seraph approval.
