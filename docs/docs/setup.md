---
sidebar_position: 2
---

# Setup Guide

Complete instructions for getting Seraph fully running with all features.

## Prerequisites

| Requirement | Why |
|---|---|
| [Docker Desktop](https://www.docker.com/products/docker-desktop/) | Runs backend, frontend, and sandbox containers |
| [uv](https://docs.astral.sh/uv/) | Python package manager (used by the daemon and scripts) |
| macOS 13+ (Ventura) | Required for the native screen daemon (PyObjC, AppleScript) |
| Python 3.12+ | Daemon runtime (outside Docker) |
| [OpenRouter](https://openrouter.ai/) account | LLM API access (powers the agent) |

## Configuration

Seraph starts without a provider key. Deployment settings live in `.env.dev` at
the project root, but the governed OpenRouter route is configured in the app,
not through environment model variables.

### OpenRouter (retired; historical, Settings → Diagnostics → Retired OpenRouter)

1. Open **Settings → Diagnostics**, expand **Retired OpenRouter**, and fill in the **text** route:
   an OpenRouter model ID (`provider/model`), an explicit upstream allow-list,
   and the write-only API key (stored in the vault; only a fingerprint is shown).
2. Keep the default text capabilities (`text`, `tool use`, `structured output`,
   `streaming`): direct chat streams and agent turns call tools.
3. Optionally set **Context window tokens**; it is independent of max output
   tokens and defaults to 65,536 when left blank. The value is your assertion
   about the model: Seraph does not check it against the model's real context
   length, so set it no higher than the model supports.
4. Enter the **monthly ceiling** and the per-call **request cost bound** in
   dollars (the micro-USD value is previewed; the bound is prefilled at $0.50),
   acknowledge cloud egress, and save. Saving and status reads never call a
   provider.

   The request bound is a reservation, not a provider-side price cap: the
   output is capped by max output tokens, but OpenRouter bills what the call
   actually costs. **If a call is billed above its bound, Seraph records the
   overrun and blocks every further OpenRouter call** (chat, agent turns and
   background jobs) until you review it: **Inference accounting** shows each
   overrun charge and the minimum bound; raise the request bound to at least
   that amount and save the setup again (a lower bound is refused with the
   required minimum), then press **Prove route** again, because the new bound
   changes the route. Chat names this as "an earlier call was billed above its
   request cost bound". Size the bound for a full prompt window plus the output
   cap: the panel previews that worst case in tokens and, if you enter the
   model's $/M prices (preview only, not saved), in dollars, and warns when the
   bound is below it.
5. In the canary section, choose a **proof lifetime** (1, 8 or 24 hours) and
   press **Prove route**. It runs one canary per required capability plus
   `health` and `latency_ms`. Each canary is one real call to the selected
   profile: NEAR bills it; a call to your own server costs whatever your
   server costs.
   The chat composer shows the remaining proof lifetime; when a proof expires,
   chat says which capability to re-prove instead of a generic setup error.

Vision and embedding routes are separate and need their own purpose
acknowledgement. `OPENROUTER_API_KEY` in the environment is used only when a
saved setup explicitly references it; a key entered in Settings is stored in the
vault. `DEFAULT_MODEL` and the routing variables below do not select the
governed route.

### Background jobs

Once the text route is ready, scheduled jobs may call it: strategist tick
(about 96 calls/day at the default 15-minute interval), memory consolidation,
daily briefing, evening review, activity digest, weekly review, end-of-day
report analysis, the screenshot observation digest, guardian opportunity
assessment (one call per queued opportunity, at most 16 per tick) and
screenshot folder analysis (one vision call per pending screenshot). They are on
by default.
**Settings → Automation → Background jobs** lists each job with an on/off
switch; its approximate calls/day are under **Details**. A switched-off job makes
no model call and shows `skipped: disabled by operator`. The memory
consolidation switch also stops the consolidation that otherwise runs after a
reply, after a workflow, before context compaction and when a session is
deleted. With guardian opportunity assessment off, queued opportunities stay
visible with the reason until their deadline, then close as expired; an
opportunity you cancelled stays cancelled. A switch stops new calls only: an
assessment already admitted before you switched it off still makes its call,
and a screenshot analysis run already in progress finishes its current batch.
Not covered by these switches: chat title generation (one text call per new
conversation) and **Reanalyze** on a single screenshot, which is an explicit
action and runs even while screenshot folder analysis is off. If the
stored switches become unreadable, every scheduled model call pauses and the
panel asks you to set every job and confirm before replacing them.
To stop all scheduled work, including Work dispatch, put this in
`<workspace>/composition.patch.json` and restart (add only the row if the file
already exists):
`{"schema": "seraph-composition-patch.v1", "rows": [{"id": "seraph.scheduler.v1#enabled", "value": false}]}`.
The old `SCHEDULER_ENABLED` variable is removed; `SCHEDULER_ENABLED=false`
without that row stops Seraph from starting.

### Optional model settings

| Variable | Default | Description |
|---|---|---|
| `MODEL_TEMPERATURE` | `0.7` | Sampling temperature for legacy callers |
| `MODEL_MAX_TOKENS` | `4096` | Max tokens per response requested by chat |
| `AGENT_MAX_STEPS` | `10` | Max reasoning steps per turn |
| `DEBUG` | `false` | Enable debug logging |

### Optional runtime routing settings

These control which model/profile a specific runtime path uses, plus how that path falls back if its primary target fails:

| Variable | Default | Description |
|---|---|---|
| `LOCAL_MODEL` | (empty) | Model id for the local runtime profile |
| `LOCAL_LLM_API_BASE` | (empty) | API base for the local runtime profile |
| `LOCAL_RUNTIME_PATHS` | (empty) | Comma-separated runtime paths or glob patterns that should prefer the local profile |
| `RUNTIME_PROFILE_PREFERENCES` | (empty) | Semicolon-separated `runtime_path=profile_a|profile_b` preference chains; `runtime_path` may be exact or a glob. Quote this value in `.env.*` files because `manage.sh` sources them as shell |
| `RUNTIME_POLICY_INTENTS` | (empty) | Semicolon-separated `runtime_path=intent_a|intent_b` policy intents such as `local_first`, `fast`, `cheap`, `reasoning`, or `tool_use`; `runtime_path` may be exact or a glob |
| `RUNTIME_POLICY_SCORES` | (empty) | Semicolon-separated `runtime_path=intent_a:weight|intent_b:weight` entries that weight matched policy intents when ranking fallback and alternate targets |
| `RUNTIME_MODEL_OVERRIDES` | (empty) | Comma-separated `runtime_path=model` or `runtime_path=profile:model` entries; `runtime_path` may be exact or a glob |
| `RUNTIME_FALLBACK_OVERRIDES` | (empty) | Semicolon-separated `runtime_path=model_a|model_b` fallback chains; `runtime_path` may be exact or a glob |
| `PROVIDER_CAPABILITY_OVERRIDES` | (empty) | Semicolon-separated `model_or_glob=capability_a|capability_b` tags used when matching `RUNTIME_POLICY_INTENTS` |
| `FALLBACK_MODEL` | (empty) | Legacy single fallback target |
| `FALLBACK_MODELS` | (empty) | Comma-separated ordered global fallback chain |
| `FALLBACK_LLM_API_BASE` | (empty) | Optional API base override for fallback calls |

Examples:

```bash
LOCAL_RUNTIME_PATHS=chat_agent,session_consolidation,daily_briefing
RUNTIME_PROFILE_PREFERENCES="chat_agent=local|default;session_consolidation=local|default"
RUNTIME_POLICY_INTENTS="chat_agent=local_first|reasoning|tool_use;session_title_generation=fast|cheap"
RUNTIME_POLICY_SCORES="chat_agent=reasoning:5|tool_use:4;session_title_generation=fast:5|cheap:3"
RUNTIME_MODEL_OVERRIDES=chat_agent=default:openai/gpt-4.1-mini,session_consolidation=default:openai/gpt-4o-mini
RUNTIME_FALLBACK_OVERRIDES="chat_agent=openai/gpt-4.1-mini|openai/gpt-4.1-nano;session_title_generation=openai/gpt-4o-mini|openai/gpt-4.1-mini"
PROVIDER_CAPABILITY_OVERRIDES="openrouter/anthropic/claude-sonnet-4=reasoning|tool_use;openai/gpt-4o-mini=fast|cheap;openai/gpt-4.1-mini=reasoning|tool_use"
```

Pattern-based examples for dynamic runtime paths:

```bash
LOCAL_RUNTIME_PATHS=mcp_*
RUNTIME_PROFILE_PREFERENCES="mcp_*=local|default"
RUNTIME_POLICY_INTENTS=mcp_*=local_first|tool_use
RUNTIME_POLICY_SCORES=mcp_*=tool_use:5
RUNTIME_MODEL_OVERRIDES=mcp_*=openai/gpt-4.1-mini,mcp_github_actions=local:ollama/coder
RUNTIME_FALLBACK_OVERRIDES="mcp_*=openai/gpt-4.1-mini|openai/gpt-4.1-nano;mcp_github_actions=openai/gpt-4o-mini|openai/gpt-4.1-mini"
PROVIDER_CAPABILITY_OVERRIDES=openai/gpt-4.1-mini=reasoning|tool_use;openai/gpt-4o-mini=fast|cheap
```

Current built-in runtime paths include `chat_agent`, `onboarding_agent`, `strategist_agent`, `context_window_summary`, `session_title_generation`, `session_consolidation`, `daily_briefing`, `evening_review`, `activity_digest`, and `weekly_activity_review`.

### Optional scheduling settings

These control when proactive features run (briefings, reviews, working hours):

| Variable | Default | Description |
|---|---|---|
| `USER_TIMEZONE` | `UTC` | Your timezone (e.g., `America/New_York`) |
| `WORKING_HOURS_START` | `9` | Hour (24h) when working hours begin |
| `WORKING_HOURS_END` | `17` | Hour (24h) when working hours end |
| `MORNING_BRIEFING_HOUR` | `8` | Hour for the daily morning briefing |
| `EVENING_REVIEW_HOUR` | `21` | Hour for the evening review |
| `MEMORY_CONSOLIDATION_INTERVAL_MIN` | `30` | Minutes between memory consolidation runs |
| `GOAL_CHECK_INTERVAL_HOURS` | `4` | Hours between goal progress checks |
| `CALENDAR_SCAN_INTERVAL_MIN` | `15` | Minutes between calendar scans |
| `STRATEGIST_INTERVAL_MIN` | `15` | Minutes between strategist ticks |
| `ACTIVITY_DIGEST_HOUR` | `20` | Hour for the daily screen activity digest |
| `WEEKLY_REVIEW_HOUR` | `18` | Hour for the Sunday weekly activity review |
| `SCREEN_OBSERVATION_RETENTION_DAYS` | `90` | Days to keep screen observations before cleanup |

### Optional observer settings

These control the observer system and proactive behavior:

| Variable | Default | Description |
|---|---|---|
| `PROACTIVITY_LEVEL` | `3` | Proactivity scale (1–5, higher = more proactive) |
| `OBSERVER_GIT_REPO_PATH` | (empty) | Path to a git repo for commit-aware context |
| `DEEP_WORK_APPS` | (empty) | Comma-separated extra app keywords that trigger deep work state |

### Optional timeout settings

These control execution timeouts for agent and tool operations:

| Variable | Default | Description |
|---|---|---|
| `AGENT_CHAT_TIMEOUT` | `120` | Seconds before chat agent execution times out |
| `AGENT_STRATEGIST_TIMEOUT` | `60` | Seconds before strategist agent times out |
| `AGENT_BRIEFING_TIMEOUT` | `60` | Seconds before daily briefing / evening review times out |
| `CONSOLIDATION_LLM_TIMEOUT` | `30` | Seconds before memory consolidation LLM call times out |
| `WEB_SEARCH_TIMEOUT` | `15` | Seconds before web search times out |
| `BROWSER_SITE_ALLOWLIST` | empty | Comma-separated domain allowlist applied to `browse_webpage` and `web_search`; when set, only matching domains and subdomains are allowed |
| `BROWSER_SITE_BLOCKLIST` | empty | Comma-separated domain blocklist applied to `browse_webpage` and `web_search` in addition to internal/private network blocking |

### Optional context window settings

These control how conversation history is trimmed before being sent to the LLM:

| Variable | Default | Description |
|---|---|---|
| `CONTEXT_WINDOW_TOKEN_BUDGET` | `12000` | Max tokens for conversation history |
| `CONTEXT_WINDOW_KEEP_FIRST` | `2` | Always keep first N messages (preserves onboarding context) |
| `CONTEXT_WINDOW_KEEP_RECENT` | `20` | Always keep last N messages |

### Optional delegation settings

Recursive delegation is an experimental feature where the agent delegates to specialist sub-agents:

| Variable | Default | Description |
|---|---|---|
| `USE_DELEGATION` | `false` | Enable orchestrator + specialist agents mode. Deprecated (#1338): prefer the patch row `seraph.delegation.v1#enabled` in `<workspace>/composition.patch.json` |
| `DELEGATION_MAX_DEPTH` | `1` | Max nesting depth (1 = orchestrator → specialists) |
| `ORCHESTRATOR_MAX_STEPS` | `8` | Max delegation steps for orchestrator |

### Optional LLM call logging settings

These control per-call observability logging for all LiteLLM calls (direct and via smolagents):

| Variable | Default | Description |
|---|---|---|
| `LLM_LOG_ENABLED` | `true` | Enable LLM call logging to JSONL file |
| `LLM_LOG_CONTENT` | `false` | Include full messages and response text (large, privacy-sensitive) |
| `LLM_LOG_DIR` | `/app/logs` | Directory for log files |
| `LLM_LOG_MAX_BYTES` | `52428800` | Max bytes per log file before rotation (default 50 MB) |
| `LLM_LOG_BACKUP_COUNT` | `5` | Number of rotated log files to keep |

All settings with their defaults are defined in `backend/config/settings.py`.

## Start the local direct stack

This is the recommended path for browser development because it always loads the repo-root `.env.dev` before starting services.

```bash
./manage.sh -e dev local up
```

This starts:
- **backend** (`localhost:8004`) — FastAPI; restart the stack after a code change
- **frontend** (`localhost:3001`) — Vite dev server

Useful local commands:

```bash
./manage.sh -e dev local status
./manage.sh -e dev local logs backend
./manage.sh -e dev local logs frontend
./manage.sh -e dev local down
```

For live observation from a managed Codex/Desktop shell, use foreground mode and keep the session open:

```bash
./manage.sh -e dev local run
```

Managed command sessions can clean up background children after the command returns. In that environment, `local up` may briefly print successful backend/frontend PIDs and then leave no running services, no PID files, `local status` reporting stopped, and immediate `curl` failures on `127.0.0.1:8004` or `127.0.0.1:3001`. Use `local run` when chatting with Seraph or watching live behavior because it keeps the stack attached while tailing backend, frontend, and daemon logs.

Before declaring the app ready for a live chat test, verify all three:

```bash
./manage.sh -e dev local status
curl -sS http://127.0.0.1:8004/health
curl -sS -I http://127.0.0.1:3001/
```

When finished, stop through the same lifecycle entry point:

```bash
./manage.sh -e dev local down
```

Local VLM/GPU topology for screenshot analysis and local Gemma routing:

```text
Seraph frontend       http://127.0.0.1:3001
  -> Seraph backend   http://127.0.0.1:8004
  -> Mac VLM wrapper  http://127.0.0.1:8000
  -> GPU model server http://192.168.1.26:8000/v1
```

The Mac VLM wrapper runs through Docker Compose from `/Users/bigcube/Desktop/repos/vlm-screenshot-server`; do not run the native Python wrapper for normal operation:

```bash
cd /Users/bigcube/Desktop/repos/vlm-screenshot-server
docker compose up -d --build
```

Verify both local services and the GPU edge before declaring the system ready:

```bash
cd /Users/bigcube/Desktop/repos/vlm-screenshot-server
docker compose ps
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/health/backend

cd /Users/bigcube/Desktop/repos/seraph
curl http://127.0.0.1:8004/health
```

Docker Desktop must be running on the Mac for this path. If `/health/backend` returns `502`, Seraph and the wrapper can be up while the wrapper still cannot reach the GPU model server at `192.168.1.26:8000/v1`.

Defaults for the local direct stack:

| Setting | Default |
|---|---|
| Frontend port | `3001` |
| Backend port | `8004` |
| Workspace dir | `/tmp/seraph-dev-data` |
| LLM log dir | `/tmp/seraph-dev-logs` |

Override them when needed:

```bash
LOCAL_FRONTEND_PORT=3100 LOCAL_BACKEND_PORT=8100 ./manage.sh -e dev local up
```

## Start the Docker stack

```bash
./manage.sh -e dev up -d
```

This starts four containers. Published ports bind to host loopback
(`127.0.0.1`) only, so the backend and the Vite dev server are not reachable
from other machines on your network. The frontend container listens on all of
its own interfaces through `SERAPH_DEV_SERVER_HOST=0.0.0.0`; outside Docker the
Vite dev server binds `127.0.0.1` unless you set that variable.

- **backend-dev** (`localhost:8004`) — FastAPI; run `./manage.sh -e dev restart backend-dev` after a code change
- **sandbox-dev** — snekbox (sandboxed shell execution)
- **http-mcp** — FastMCP HTTP request tool server (internal network only)
- **frontend-dev** (`localhost:3000`) — Vite dev server

Verify everything is running:

```bash
# Health check
curl http://localhost:8004/health

# Open the UI
open http://localhost:3000

# Swagger API docs
open http://localhost:8004/docs
```

## Screen daemon

The native macOS daemon runs **outside Docker** and posts the active window context to the backend. This enables context-aware features like deep work detection.

:::warning
The daemon is a **standalone native process** — it is not managed by Docker. Stopping Docker services (`./manage.sh -e dev down`) does **not** stop the daemon. If the daemon was started with `--ocr`, it will continue capturing and analyzing screenshots even when the backend is down. Always stop the daemon explicitly when you're done.
:::

### Starting the daemon

```bash
./daemon/run.sh --verbose
```

To start the daemon automatically with `./manage.sh -e dev up -d`, set in `.env.dev`:

```bash
DAEMON_ENABLED=true
DAEMON_ARGS=--verbose
```

### Stopping the daemon

```bash
./manage.sh -e dev daemon stop
```

Or manually:

```bash
# Find the daemon process
ps aux | grep seraph_daemon | grep -v grep

# Kill it by PID
kill <pid>
```

### Daemon status

```bash
./manage.sh -e dev daemon status
```

### Daemon management commands

| Command | Description |
|---|---|
| `./manage.sh -e dev daemon start` | Start the daemon |
| `./manage.sh -e dev daemon stop` | Stop the daemon |
| `./manage.sh -e dev daemon status` | Check if the daemon is running |
| `./manage.sh -e dev daemon logs` | View daemon logs |

On first run, macOS will prompt for **Accessibility** permission (needed to read window titles):

1. Open **System Settings > Privacy & Security > Accessibility**
2. Click **+** and add your terminal app (Terminal, iTerm2, Warp, etc.)
3. Toggle it **on**

This is a one-time grant. The daemon will then report the frontmost app and window title every 5 seconds.

### Daemon options

| Flag | Default | Description |
|---|---|---|
| `--url` | `http://localhost:8004` | Backend base URL |
| `--interval` | `5` | Poll interval in seconds |
| `--idle-timeout` | `300` | Seconds of inactivity before skipping POSTs |
| `--verbose` | off | Log every context POST |

## Optional: Screen Activity Tracking

Screen analysis ingests local screenshot files from the configured screenshot folder, stores observations, and powers daily/weekly activity digests. Seraph does not own screenshot capture cadence for this path.

```bash
# Apple Vision (local, free, ~200ms per capture)
./daemon/run.sh --ocr --verbose

# OpenRouter cloud analysis (Gemini 2.5 Flash Lite, structured JSON, ~$1.30/mo)
OPENROUTER_API_KEY=<openrouter_api_key> ./daemon/run.sh --ocr --ocr-provider openrouter --verbose

# With custom app blocklist
./daemon/run.sh --ocr --ocr-provider openrouter --blocklist-file ~/blocklist.json --verbose
```

| Provider | Pros | Cons |
|---|---|---|
| `apple-vision` (default) | Free, offline, fast (~200ms) | Text-only, no layout understanding |
| `openrouter` | Structured JSON output, understands layout | Requires API key, small cost |

### Screen analysis options

| Flag | Default | Description |
|---|---|---|
| `--ocr` | off | Enable screenshot analysis on context switch |
| `--ocr-provider` | `apple-vision` | `apple-vision` (local) or `openrouter` (cloud, structured) |
| `--ocr-model` | `google/gemini-2.5-flash-lite` | Model for OpenRouter provider |
| `--openrouter-api-key` | `$OPENROUTER_API_KEY` | API key for OpenRouter provider |
| `--blocklist-file` | (none) | Path to JSON blocklist config (extends built-in defaults) |

### Screen Recording permission

OCR requires the **Screen Recording** permission:

1. Open **System Settings > Privacy & Security > Screen & System Audio Recording** (or **Screen Recording** on older macOS)
2. Click **+** and add your terminal app
3. Toggle it **on**

**Note:** Starting with macOS Sequoia (15.0), the system shows a monthly confirmation prompt asking if you want to continue allowing screen recording. This cannot be suppressed. If permission is revoked, the daemon continues in window-only mode.

## Optional: Stdio MCP Proxy

The stdio proxy wraps stdio-only MCP servers (like `github-mcp-server` or `things-mcp`) as HTTP endpoints so the Dockerized backend can connect to them. It runs natively on macOS so proxied tools can access system APIs (AppleScript, URL schemes, etc.).

### Configuration

Add entries to `data/stdio-proxies.json`:

```json
{
  "proxies": {
    "things3": {
      "command": "uvx",
      "args": ["things-mcp"],
      "port": 8100,
      "enabled": true,
      "description": "Things3 task manager"
    }
  }
}
```

### Start the proxy

```bash
./manage.sh -e dev proxy start
```

Then register the proxied server with the backend:

```bash
./mcp.sh add things3 http://host.docker.internal:8100/mcp --desc "Things3 task manager"
```

To start the proxy automatically with `./manage.sh -e dev up -d`, set in `.env.dev`:

```bash
PROXY_ENABLED=true
PROXY_ARGS=--verbose
```

## Optional: MCP Servers

Seraph supports plug-and-play MCP server integration. Servers are configured in `data/mcp-servers.json` and can be managed three ways:

- **CLI**: `./mcp.sh list`, `add <name> <url>`, `remove`, `enable`, `disable`, `test` — when the backend is running, `mcp.sh` calls the API for live-reload; falls back to direct file editing when offline
- **Settings UI**: Add/remove/toggle servers in the Settings panel
- **REST API**: `GET/POST /api/mcp/servers`, `PUT/DELETE /api/mcp/servers/{name}`

No config file = no MCP tools, no errors. See `data/mcp-servers.example.json` for the format.

### Things3 Example

If you use [Things3](https://culturedcode.com/things/) for task management, Seraph can read and create tasks via MCP (22 tools).

1. Install and start the MCP server as a LaunchAgent:
   ```bash
   ./scripts/install-things-mcp.sh
   ```

2. Grant **Full Disk Access** to `uvx` (path shown by the script, typically `/opt/homebrew/bin/uvx`):
   - **System Settings > Privacy & Security > Full Disk Access** > **+** > enter the path

3. Restart the service:
   ```bash
   launchctl kickstart -k gui/$(id -u)/com.seraph.things-mcp
   ```

4. Register the server:
   ```bash
   ./mcp.sh add things3 http://host.docker.internal:9100/mcp --desc "Things3 task manager"
   ```

5. Restart the backend and check for `Connected to MCP server: 22 tools loaded` in logs.

See **[Things3 MCP Integration](./integrations/things3-mcp)** for the full tool list, LaunchAgent management, and troubleshooting.

## Optional: Google Calendar

Seraph can read your Google Calendar as an observer data source. Upcoming events are included in the strategist's context, enabling calendar-aware proactive features (e.g., meeting detection, schedule-aware nudges). This is **not** a user-facing tool — the agent cannot create or modify calendar events directly.

**Note:** For full calendar management (create/edit/delete events), use a calendar MCP server instead.

### 1. Create OAuth credentials

1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Create a new project (or use an existing one)
3. Enable the **Google Calendar API**
4. Go to **APIs & Services > Credentials** > **Create Credentials** > **OAuth client ID**
5. Application type: **Desktop app**
6. Configure the **OAuth consent screen** (External is fine for personal use; add yourself as a test user)
7. Download the credentials JSON file

### 2. Mount the credentials

Place the downloaded file at:

```
backend/config/google_credentials.json
```

This directory is volume-mounted into Docker at `/app/config/`, so the backend can access it at `/app/config/google_credentials.json`.

### 3. First-run OAuth flow

On the first calendar scan, the backend will initiate an OAuth consent flow in the container logs. Follow the URL to authorize read access. A token file (`google_calendar_token.json`) is created automatically in the backend data directory.

After initial authorization, the token refreshes automatically. If no credentials are configured, the calendar source silently returns empty — no errors are raised.

## Optional: GitHub MCP

GitHub MCP integration is **currently disabled** (commented out in `docker-compose.dev.yaml`). The official `github-mcp-server` image only supports stdio transport, which doesn't work in a container network.

Two options are available:

- **Stdio proxy**: Use the stdio proxy (`mcp-servers/stdio-proxy/`) to wrap `github-mcp-server` as an HTTP endpoint. Add it to `data/stdio-proxies.json`, start with `./manage.sh -e dev proxy start`, then register with `./mcp.sh add github http://host.docker.internal:<port>/mcp`.
- **GitHub's hosted MCP endpoint**: `https://api.githubcopilot.com/mcp/` — register directly with `./mcp.sh add github https://api.githubcopilot.com/mcp/` and configure a GitHub token via the Settings UI.

## Optional: SKILL.md Skills

Skills are zero-code markdown capability contributions that extend the agent's behavior. Drop a `.md` file in `data/skills/` with YAML frontmatter and the agent gains new capabilities via prompt injection.

```yaml
---
name: code-review
description: Reviews code for quality and best practices
requires:
  tools: [read_file]
user_invocable: true
enabled: true
---

When asked to review code, follow these steps:
1. Read the file(s) mentioned
2. Check for security issues, performance problems, and style violations
3. Provide specific, actionable feedback
```

Skills can be managed via:
- **Settings UI**: Toggle skills on/off in the Settings panel
- **REST API**: `GET /api/skills`, `PUT /api/skills/{name}`, `POST /api/skills/reload`
- **Tool gating**: Skills with `requires.tools` only activate when required tools are available
- **Extension doctor security scan**: packaged skills, workflows, and prompt packs are rejected if they contain instruction-override, prompt/secret exfiltration, or approval-bypass phrases that look like executable prompt injection rather than documentation/examples

Eight bundled skills: `daily-standup`, `code-review`, `goal-reflection`, `weekly-planner`, `morning-intention`, `evening-journal`, `moltbook` (requires `http_request`), `web-briefing` (requires `http_request` + `web_search`).

## Retired: Village Map Editor

The standalone village map editor is retired and no longer part of the supported Seraph product surface. The active repo no longer ships the `editor/` app.

## Resetting everything

To start completely fresh (useful for testing onboarding):

```bash
./reset.sh        # Reset dev environment (default)
./reset.sh prod   # Reset prod environment
```

This stops containers, prunes Docker images/volumes, deletes all persistent data (database, memories, soul file, OAuth tokens, logs), and rebuilds from scratch.

Also clear browser state:

```js
// In browser DevTools console
localStorage.clear()
```

## Troubleshooting

| Problem | Cause | Fix |
|---|---|---|
| `curl: (7) Failed to connect to localhost:8004` | Backend not running | `./manage.sh -e dev up -d` and check `./manage.sh -e dev logs -f backend-dev` |
| `local up` reports started, then `local status` says stopped and `pids/` is empty | Managed Codex/Desktop command session cleaned up background children after the command returned | Use `./manage.sh -e dev local run` for live observation, keep it open, verify health with `curl -sS http://127.0.0.1:8004/health`, and stop with `./manage.sh -e dev local down` |
| `credential_missing` or chat blocked before any provider request | Missing key, route, consent or proof | Open Settings → Model (the chat error's **Open Settings** button goes there); the Model card names the one missing step and its button fixes it |
| Daemon: "No window title" / title is always None | Accessibility permission not granted | Grant in **System Settings > Privacy & Security > Accessibility** |
| Daemon: "Backend not reachable" | Backend not running or wrong URL | Start backend first; check `--url` flag |
| Daemon still capturing after stopping services | Daemon runs outside Docker and isn't stopped by `docker compose down` | Run `./manage.sh -e dev daemon stop` or `kill <pid>` |
| Daemon exits immediately | Missing PyObjC | Run `cd daemon && uv pip install -r requirements.txt` |
| `Failed to connect to MCP server` | Things3 MCP not running | Check: `curl http://localhost:9100/mcp`; ensure LaunchAgent is loaded |
| `unable to open database file` (Things3) | Full Disk Access not granted to `uvx` | Grant FDA, then restart the things-mcp service |
| Google Calendar: "credentials not found" | Missing `google_credentials.json` | Place OAuth credentials at `backend/config/google_credentials.json` |
| Google Calendar: OAuth flow fails | Container can't open browser | Copy the auth URL from container logs and open it in your host browser |
