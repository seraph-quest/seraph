# Apple Edge MCP Server (`mcp-servers/apple-edge`)

Optional, **disabled-by-default** (`enabled: false`, `location: edge`) stdio MCP server exposing macOS Reminders, Calendar, and Notes through parameterized `osascript` (`on run argv`).

## Security & Authority Guarantees
- **Disabled by default:** Not enabled automatically and never contacts macOS TCC in CI.
- **No AppleScript injection:** Every untrusted value is passed via positional `argv` (`osascript -e <static_script> -- ...`), never interpolated into script source.
- **Approval-gated writes:** `apple_reminders_create` and `apple_calendar_event_create` fail closed unless `confirmed: true` (strict boolean) is supplied after Seraph operator approval (`guardian_wins`).
- **Control-character & bound checks:** Rejects control characters, oversized strings, invalid ISO-8601 timestamps, extra fields, and out-of-range limits.
- **Non-macOS fail-closed:** `SubprocessAppleScriptAdapter` refuses execution when `sys.platform != "darwin"`.

## Enabling Manually (macOS only)
Merge [seraph.plugins.example.yaml](./seraph.plugins.example.yaml) into your workspace `seraph.plugins.yaml`, set `enabled: true`, grant macOS Automation permissions for Reminders/Calendar/Notes, and reload via Armory or `POST /api/mcp/reload`.
