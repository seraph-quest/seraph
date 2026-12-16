# Seraph Native macOS Daemon

> **Partial/transitional implementation:** This daemon posts to either the
> loopback Seraph backend or a paired GPU/Linux-hosted Seraph core over
> Tailscale Serve HTTPS (`https://<host>.ts.net`, [#1600](https://github.com/seraph-quest/seraph/issues/1600)); see
> [ADR-004](../docs/implementation/decisions/004-gpu-core-mac-edge-topology.md).
> This README describes current behavior.

Lightweight polling daemon that captures the active window (app name + window title) and posts it to the Seraph backend. Runs natively on macOS — outside Docker.

## Running the Full Project

Seraph has three components: **backend + frontend** (Docker) and the **screen daemon** (native macOS).

### Prerequisites

- Docker Desktop
- [uv](https://docs.astral.sh/uv/) package manager

The daemon needs no provider key and makes no cloud model call. Screenshot
analysis runs in the backend on the governed NEAR TEE vision slot (ADR-035),
configured in the cockpit's model settings with its own API key, purpose
consent, catalog check and capability check. OpenRouter is retired.

### 1. Configure environment

Copy the env file if it does not exist yet (`cp env.dev.example .env.dev`).
Core startup needs no provider key.

### 2. Start backend + frontend (Docker)

```bash
./manage.sh -e dev up -d
```

This starts three containers:
- **backend-dev** (`localhost:8004`) — FastAPI + uvicorn
- **sandbox-dev** — snekbox (sandboxed shell execution)
- **frontend-dev** (`localhost:3000`) — Vite dev server

### 3. Start the screen daemon (native macOS, separate terminal)

```bash
./daemon/run.sh --verbose
```

The daemon runs outside Docker and posts active window context to the backend every few seconds.
It also polls for pending native Seraph notifications and displays them through macOS Notification Center when the browser surface is unavailable.

### Optional: Things3 MCP integration

If you use Things3 for task management, start the MCP server on your host:

```bash
THINGS_MCP_TRANSPORT=http THINGS_MCP_PORT=9100 uvx things-mcp
```

The backend connects to it via `http://host.docker.internal:9100/mcp` (configured in `.env.dev`).

### Resetting everything

To start completely fresh (useful for testing onboarding), run from the project root:

```bash
./reset.sh        # Resets dev environment (default)
./reset.sh prod   # Resets prod environment
```

This stops all containers, prunes Docker images/volumes, deletes all persistent data (database, memories, soul file, logs), and rebuilds from scratch. You'll also want to clear browser localStorage (`localStorage.clear()` in DevTools).

## Prerequisites

- macOS 13+ (Ventura or later)
- Python 3.12+
- [uv](https://docs.astral.sh/uv/) package manager

## Quick Start

```bash
./daemon/run.sh
```

This syncs dependencies and starts the daemon in one command.

## Manual Install

```bash
cd daemon
uv pip install -r requirements.txt
```

## Run

```bash
uv run python seraph_daemon.py
```

### Options

| Flag | Default | Description |
|------|---------|-------------|
| `--url` | `http://localhost:8004` | Backend base URL |
| `--interval` | `5` | Poll interval in seconds |
| `--idle-timeout` | `300` | Seconds of inactivity before skipping POSTs |
| `--verbose` | off | Log every context POST |

Example with all options:

```bash
python seraph_daemon.py --url http://localhost:8004 --interval 3 --idle-timeout 600 --verbose
```

### Screen Analysis Options

Screen analysis is opt-in and runs **on context switch** (not a timer). The daemon makes **no cloud model call** ([ADR-035](../docs/implementation/decisions/035-near-tee-hosted-inference-only.md)): it captures the screen, runs on-device Apple Vision OCR, and uploads the allowed capture to the local backend, which runs the governed vision analysis. Blocked apps (password managers, banking, etc.) are never screenshotted or uploaded.

| Flag | Default | Description |
|------|---------|-------------|
| `--ocr` | off | Enable screen capture on context switch |
| `--ocr-provider` | `apple-vision` | Local OCR provider: `apple-vision` (on-device) is the only choice. The cloud-backed `codex-local` provider was removed by operator decision on 2026-11-13 (ADR-035); the CLI refuses it, and a `codex-local` value from backend settings falls back to `apple-vision` |
| `--ocr-model` | — | Deprecated and ignored (`apple-vision` takes no model) |
| `--preserve-captures` | `$SERAPH_PRESERVE_SCREEN_CAPTURES` | Preserve allowed screenshots, redacted provider output, and normalized JSON artifacts locally when the backend did not store the upload (unpaired, failed, blocked, oversize); a capture the backend stored is not archived again |
| `--capture-archive-dir` | `$SERAPH_SCREEN_CAPTURE_ARCHIVE_DIR` or `~/Library/Application Support/Seraph/artifacts/screen-captures` | Local directory for preserved artifacts; pruned to the backend's `archive_max_mb` and `archive_retention_days` (#1263) |
| `--edge-device-id` | `$SERAPH_EDGE_DEVICE_ID` | Paired edge device id used to authenticate capture uploads |
| `--edge-pairing-id` | `$SERAPH_EDGE_PAIRING_ID` | Paired edge pairing id used to authenticate capture uploads |
| `--edge-credential-file` | `$SERAPH_EDGE_CREDENTIAL_FILE` | Private (`0600`) file holding the paired edge credential. `SERAPH_EDGE_CREDENTIAL` also works; there is deliberately no flag for the raw credential |
| `--blocklist-file` | (none) | Path to JSON blocklist config (extends built-in defaults) |
| `--ocr-interval` | (deprecated) | Ignored — OCR now runs on context switch |

Examples:

```bash
# On-device OCR only (captures stay local; no upload configured)
./daemon/run.sh --ocr --verbose

# On-device OCR plus authenticated local capture upload
SERAPH_EDGE_DEVICE_ID=<device_id> SERAPH_EDGE_PAIRING_ID=<pairing_id> \
  SERAPH_EDGE_CREDENTIAL_FILE=~/.seraph/edge-credential \
  ./daemon/run.sh --ocr --blocklist-file ~/blocklist.json --verbose
```

### Local capture upload

When screen analysis is enabled and the upload is configured, each allowed capture is sent to `POST /api/observer/captures` on either the **loopback** backend (`localhost`, `127.0.0.1`, `::1`) or a paired Seraph core over **Tailscale Serve HTTPS** (`https://<node>.<tailnet>.ts.net`, [#1600](https://github.com/seraph-quest/seraph/issues/1600)); any other host or plain HTTP remote host is refused. The request carries the PNG, app name, window title, capture time, a unique `capture_id` and the bounded local analysis (Apple Vision text up to 8 KiB; the backend rejects any other `local_analysis.provider`). The backend stores that analysis on the observation (summary, activity, project) so digests and reports use it until the governed NEAR TEE vision analysis of that capture succeeds; the screen-analysis settings the daemon reads report `daemon_cloud_provider: null`, and a backend `provider` such as `near_tee` names the backend's route, never a daemon provider.

- **Authentication:** the scoped paired-edge credential returned once by node pairing (`POST /api/nodes/pairings/pair`; the same credential the paired edge transport uses), sent as `Authorization: Bearer` with `X-Seraph-Node-Device` / `X-Seraph-Node-Pairing`. The daemon sends no `Origin` and no cookie; for this one path the backend then checks only the host allow-list, and the credential stays mandatory. A request that carries a cookie or an `Origin` must still pass the normal origin check, and a browser session cookie is never upload authority. The pairing's stored policy must allow capability `media.ingest`, purpose `screen_capture`, the image type and its size.
- **Backend checks:** screen analysis must be enabled; built-in blocklisted apps are rejected (a local `allowed_apps` override does not apply to uploads); only real PNG/JPEG bytes up to 8 MiB and 50 megapixels (read from the header before decoding); at most 30 uploads per minute per pairing; a repeated `capture_id` is idempotent.
- **Storage:** private (`0700` directory, `0600` file, atomic rename) under the screenshot folder's `.seraph-daemon-captures/`, which must be a real directory owned by the backend user (a symlinked store is refused and never cleaned). The observation goes through the same dedupe as folder images and is queued for the governed vision analysis job. After each accepted upload the backend prunes the oldest stored files until the store is at or under `archive_max_mb` (`0` = no cap); `screen_cleanup` also deletes files older than the shorter of the observation retention and `archive_retention_days`. These files are not backed up (see #1141).
- **Bounded retries:** at most two attempts per capture (only on network or 5xx errors), then a cool-down that doubles from 30 s up to 10 min (or the server's `Retry-After`) during which captures are not uploaded. There is no upload queue or poll loop.

When an upload is stored, the context post carries only `active_window`, so the same moment is not recorded twice. When a paired upload is not stored (blocked app, refused or failed upload), the context post carries the on-device OCR observation as JSON. Without pairing, the backend refuses context posts (see below).

### App Blocklist

Sensitive apps are never screenshotted. Built-in blocked apps include: password managers (1Password, Bitwarden, LastPass, etc.), banking apps, crypto wallets, and Signal.

Custom blocklist config (`--blocklist-file`):
```json
{
  "blocked_apps": ["TikTok", "Instagram"],
  "allowed_apps": ["Signal"]
}
```

- `blocked_apps`: added to defaults (case-insensitive substring match)
- `allowed_apps`: removed from defaults (overrides)

## Permissions

### Accessibility (required for window titles)

The daemon uses AppleScript to read the frontmost window title, which requires the Accessibility permission.

**To grant:**
1. Open **System Settings > Privacy & Security > Accessibility**
2. Click the **+** button
3. Add your terminal app (Terminal.app, iTerm2, Warp, etc.)
4. Toggle it **on**

This is a one-time grant — macOS will not nag you about it again.

### Automation (required for System Events)

macOS can also require Automation permission before the terminal running Seraph
may control **System Events**. When this is missing, logs or daemon status can
show `-1743`, `-10827`, or "not authorised to send Apple events".

**To grant:**
1. Open **System Settings > Privacy & Security > Automation**
2. Find the terminal app that starts Seraph
3. Enable permission to control **System Events**
4. Restart with `./manage.sh -e dev daemon start`

### Screen Recording (required for `--ocr`)

OCR mode captures screenshots to extract visible text. This requires the Screen Recording permission.

**To grant:**
1. Open **System Settings > Privacy & Security > Screen & System Audio Recording** (or **Screen Recording** on older macOS)
2. Click the **+** button
3. Add your terminal app
4. Toggle it **on**

**Note:** Starting with macOS Sequoia (15.0), the system shows a monthly confirmation prompt: *"[App] has been recording your screen. Do you want to continue allowing this?"* This cannot be suppressed. If permission is revoked, the daemon logs a warning and continues in window-only mode.

### What is NOT needed (without `--ocr`)
- **Full Disk Access** — not needed.
- **Input Monitoring** — not needed. Idle detection uses `CGEventSourceSecondsSinceLastEventType` which only returns a duration, not individual keystrokes.

## What Data is Captured

| Captured | Example | How |
|----------|---------|-----|
| App name | `VS Code` | `NSWorkspace` (no permission) |
| Window title | `main.py — seraph` | AppleScript (Accessibility) |
| Idle duration | `312.5` seconds | `CGEventSource` (no permission) |

**Not captured:** keystrokes, clipboard, file contents. When `--ocr` is enabled, screenshots of allowed apps are captured only on context switch (or the periodic capture mode). `apple-vision` OCR runs on this Mac. Captures are uploaded only to the loopback backend described above; the daemon contacts no model provider. With `--preserve-captures`, allowed screenshots, redacted provider output, and normalized JSON are archived under `--capture-archive-dir` only when the backend did not store the upload. The daemon prunes that archive (oldest whole captures first, only files it named, never through symlinks) to the `archive_max_mb` and `archive_retention_days` it received from the backend: after each archive write, when those limits change, and at UTC day rollover. Before the first successful settings fetch it deletes nothing, and it keeps the last received limits through a backend outage. When paired (with `SERAPH_EDGE_DEVICE_ID`, `SERAPH_EDGE_PAIRING_ID`, and `SERAPH_EDGE_CREDENTIAL_FILE`), the daemon sends its paired-edge headers when reading `GET /api/settings/screen-analysis` over either loopback or Tailscale Serve HTTPS (`https://<node>.<tailnet>.ts.net`); without a pairing in password-auth mode that read returns 401 and the daemon keeps its fallback/last received limits without pruning its local archive. The backend uses the same durable archive root by default, or `SCREEN_CAPTURE_ARCHIVE_DIR` when explicitly configured.

Preserved capture artifacts can be inspected through the backend from localhost only:

```bash
curl http://localhost:8004/api/observer/screen-artifacts
curl http://localhost:8004/api/observer/screen-artifacts/{observation_id}/provider-output
open http://localhost:8004/api/observer/screen-artifacts/{observation_id}/image
```

The daemon posts context to `POST /api/observer/context` (the `observation` is omitted when the capture upload was stored).

- **Authentication ([#1248](https://github.com/seraph-quest/seraph/issues/1248), [#1600](https://github.com/seraph-quest/seraph/issues/1600)):** when this Mac is paired (the same `SERAPH_EDGE_DEVICE_ID`, `SERAPH_EDGE_PAIRING_ID` and `SERAPH_EDGE_CREDENTIAL_FILE` the capture upload uses), the context post, screen-analysis settings read (`GET /api/settings/screen-analysis`), notification poll (`GET /api/observer/notifications/next`) and receipts carry the same paired-edge headers (`Authorization: Bearer`, `X-Seraph-Node-Device` / `-Pairing` / `-Extension` / `-Reference`) and no `Origin` or cookie, to either the validated loopback backend or `https://<node>.<tailnet>.ts.net` over Tailscale Serve HTTPS. The backend verifies that credential exactly as for captures (active pairing, matching identity, policy allowing `media.ingest` / `screen_capture`, and a tailnet peer IP for `https://*.ts.net`); a missing, invalid, revoked or non-tailnet credential/transport is refused. This works with or without `--ocr`.
- **Unpaired:** the daemon still posts without the credential, which the backend refuses. It logs once that context posting needs pairing and, when screen capture is enabled, keeps capturing locally.
- **Refusals:** a refused context post is logged once per state change (for example `HTTP 403, pairing_revoked`), and again only when it is accepted again or the refusal changes. `last_context_post_at` in daemon status records only accepted posts.

Example payload:
```json
{
  "active_window": "VS Code — main.py",
  "observation": {
    "app": "VS Code",
    "window_title": "main.py",
    "activity": "coding",
    "project": "seraph",
    "summary": "Editing Python file in VS Code",
    "details": ["file: main.py", "language: Python"],
    "capture_artifacts": {
      "id": "artifact-digest",
      "image_path": "~/Library/Application Support/Seraph/artifacts/screen-captures/2026-06-20/120000-vs-code-artifact.png",
      "provider_output_path": "~/Library/Application Support/Seraph/artifacts/screen-captures/2026-06-20/120000-vs-code-artifact.apple-vision.json",
      "analysis_path": "~/Library/Application Support/Seraph/artifacts/screen-captures/2026-06-20/120000-vs-code-artifact.analysis.json"
    }
  },
  "switch_timestamp": 1700000000.0
}
```

Without `--ocr`, the payload is simpler (no `observation` field):
```json
{
  "active_window": "VS Code — main.py"
}
```

## Native Notifications

When the browser is not connected but the daemon is alive, Seraph can now fall back to native macOS notifications for selected proactive messages. The daemon polls the durable backend outbox with a unique worker identity, records a fenced display attempt, shows it with `osascript`, then acknowledges that receipt so it is not replayed by another worker.

This is a first presence path, not a full desktop shell:
- notification delivery is best-effort and does not prove exactly-once OS display
- pending, claimed, display-attempted, acknowledged, failed, cancelled, and unknown states are durable in the backend
- an expired lease or daemon failure becomes `unknown` and requires explicit operator reconciliation before retry
- broader channel controls and richer desktop presence are still future work

**Receipt authentication ([#1258](https://github.com/seraph-quest/seraph/issues/1258), [#1600](https://github.com/seraph-quest/seraph/issues/1600)):** the poll (`GET /api/observer/notifications/next`) and the display-attempted, ack and fail receipts are sent without an `Origin`, so the backend accepts them only with the paired-edge credential and live owner principal. When this Mac is paired, the daemon adds the same paired-edge headers alongside `X-Seraph-Daemon-Id` to either its validated loopback backend or `https://<node>.<tailnet>.ts.net` over Tailscale Serve HTTPS. Unpaired, remote requests and receipts are refused, so the daemon will not display a notification it cannot fence.

## How It Works

1. Every `--interval` seconds, checks if the user is idle (no input for `--idle-timeout` seconds)
2. If idle, skips the POST and logs once. While there is input, an unchanged window is posted again once per `--idle-timeout` (at least every 10 minutes), so the backend knows the user is present
3. If active, reads the frontmost app name and window title
4. If the value has changed since the last POST, sends it to the backend
5. If the backend is unreachable, logs a warning and continues polling

## Running as a launchd Service (Optional)

To run the daemon automatically on login, create `~/Library/LaunchAgents/ai.seraph.daemon.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>ai.seraph.daemon</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>/path/to/seraph/daemon/seraph_daemon.py</string>
    <string>--verbose</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>/tmp/seraph-daemon.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/seraph-daemon.log</string>
</dict>
</plist>
```

Then load it:
```bash
launchctl load ~/Library/LaunchAgents/ai.seraph.daemon.plist
```

## Troubleshooting

| Problem | Cause | Fix |
|---------|-------|-----|
| "No window title" / title is always None | Accessibility permission not granted | Grant permission in System Settings (see above) |
| "Backend not reachable" warnings | Backend not running or wrong URL | Start backend with `./manage.sh -e dev up -d` |
| Daemon exits immediately | Python missing PyObjC | Run `uv pip install -r requirements.txt` |
| High CPU usage | Interval too low | Increase `--interval` (default 5s is fine) |
