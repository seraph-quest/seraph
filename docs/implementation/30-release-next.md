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

- **Docker installs ([#1135](https://github.com/seraph-quest/seraph/issues/1135)):**
  rebuild the images. On a Docker host with AppArmor (Ubuntu, Debian), install
  the backend profile once with `sudo deploy/apparmor/load.sh`; it is kept
  across reboots. Run it again after updating Seraph or AppArmor. If you run
  the image without our Compose files, give it the same security options and
  run the ownership step yourself.
- **Keep the pre-retirement backup if you might go back
  ([#1211](https://github.com/seraph-quest/seraph/issues/1211)).** The first
  start of this release takes a workspace backup, then retires the legacy
  owner. After that, v2026.12.2 and older refuse the workspace (their
  `manage.sh` says "Operator schema startup blocked"; their backend says
  "workspace requires a newer compatible runtime"). To go
  back, restore the backup that Settings → Diagnostics → Runtime host names with the older
  release's host CLI.

- **Four composition env flags are removed; use the patch rows instead**
  ([#1338](https://github.com/seraph-quest/seraph/issues/1338),
  [#1339](https://github.com/seraph-quest/seraph/issues/1339),
  [#1340](https://github.com/seraph-quest/seraph/issues/1340),
  [#1341](https://github.com/seraph-quest/seraph/issues/1341)). They were
  deprecated in v2026.12.2 and Seraph no longer reads them:

  | Removed env flag | Replacement patch row | To keep the old non-default setting |
  | --- | --- | --- |
  | `USE_DELEGATION` | `seraph.delegation.v1#enabled` | `{"id": "seraph.delegation.v1#enabled", "value": true}` |
  | `SCREENSHOT_FOLDER_INGEST_ENABLED` | `seraph.scheduler.v1#screenshot_folder_ingest` (disable-only) | `{"id": "seraph.scheduler.v1#screenshot_folder_ingest", "value": false}` |
  | `SCREENSHOT_OBSERVATION_DIGEST_ENABLED` | `seraph.scheduler.v1#screenshot_observation_digest` (disable-only) | `{"id": "seraph.scheduler.v1#screenshot_observation_digest", "value": false}` |
  | `END_OF_DAY_REPORT_ENABLED` | `seraph.scheduler.v1#end_of_day_report` (disable-only) | `{"id": "seraph.scheduler.v1#end_of_day_report", "value": false}` |

  Put the row in `<workspace>/composition.patch.json` (a new file needs the
  whole document, for example
  `{"schema": "seraph-composition-patch.v1", "rows": [{"id": "seraph.delegation.v1#enabled", "value": true}]}`),
  then delete the flag from your environment file and restart. Nothing changes
  silently:
  - a flag still set to its default (`USE_DELEGATION=false`, or `true` for the
    other three) is ignored; each boot logs a warning and writes one
    `composition_env_flag_ignored` audit event;
  - a flag whose value a patch row covers is ignored and audited the same way;
  - a flag set to its other value (`USE_DELEGATION=true`, or `false` for the
    other three) with no patch row stops Seraph from starting with
    `env_flag_retired`. The logged fix gives the exact row to add and the whole
    file to write, and says what deleting the flag alone would do: delegation
    goes off, and screenshot ingest, the screenshot digest or the end-of-day
    report comes back on.

  Settings → Automation no longer names `SCREENSHOT_FOLDER_INGEST_ENABLED` or
  `END_OF_DAY_REPORT_ENABLED` as the switch for the screenshot folder or the
  report; the settings API names the patch rows in `control_row`.

### What you will notice

- **Model calls on external content have their own routes ([#1111](https://github.com/seraph-quest/seraph/issues/1111)).**
  Mail reply drafts, meeting briefs, guardian opportunity checks, Work Board
  proposals and repository repair no longer appear as `strategist_agent`.
  Settings → Model → **External content** lists their new routes. A repository
  code-egress consent granted before the update, but not used yet, is refused
  before anything is sent, so review the source and consent again. A Work Board
  proposal that was still being generated during the update needs one retry.
  See [the guide](./12-current-app-guide.md#external-content-model-routes-1111).
- **Chat can store Vault secrets again on the Cordis agent loop
  ([#1096](https://github.com/seraph-quest/seraph/issues/1096)).** `store_secret` is no
  longer refused there. Its `value` is replaced by a `[sensitive:…]` placeholder everywhere
  except the Vault, including your stored chat message, and a tool with an undeclared
  secret-looking argument is refused. See
  [the guide](./12-current-app-guide.md) (Cordis agent loop section) for the limits.
- **Optional Coach bundle ([#1471](https://github.com/seraph-quest/seraph/issues/1471)).**
  The bundle defaults to off. The composition dump shows selection and readiness.
  See [the guide](./12-current-app-guide.md#optional-coach-bundle-1471) for the operator
  patch row and restart path.
- **Private Coach journal ([#1473](https://github.com/seraph-quest/seraph/issues/1473), [#1598](https://github.com/seraph-quest/seraph/issues/1598)).**
  The selected bundle keeps Coach records, practice, outcomes and rhythm in
  canonical state and serves them through authenticated Coach routes (Keel
  SQLite import was removed before release in #1598). See
  [Coach journal](./12-current-app-guide.md#coach-journal-1473).

- **Coach in the cockpit ([#1475](https://github.com/seraph-quest/seraph/issues/1475)).**
  The active Coach bundle adds a private journal, conversation view, review
  list, draft controls and a seven-day exercise grid. See
  [Coach in the cockpit](./12-current-app-guide.md#coach-in-the-cockpit-1475).

- **Coach on iPhone ([#1478](https://github.com/seraph-quest/seraph/issues/1478)).**
  Keel's iPhone app now talks to Seraph's Coach over Tailscale. Pair it from
  Settings → Accounts → Coach on iPhone and revoke it there. The pairing reaches
  Coach and nothing else. It stays paired when you sign out of the cockpit; it
  ends when you revoke it, your operator access is revoked, or the sign-in
  secret changes. Build and install steps are in `mobile/README.md`.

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
- **Docker installs ([#1135](https://github.com/seraph-quest/seraph/issues/1135)):**
  `run_command` and `start_process` now work in the backend container (no
  internet there). Without the AppArmor profile on an AppArmor host they
  answer `container_apparmor_profile_missing` instead of `container_unsupported`.
  The backend runs as uid/gid 10001, and on the host the data, log and
  lifecycle folders are now owned by 10001 instead of root.
- The **Native** card in Settings → Accounts is now called **Desktop**, and
  links and labels that pointed to "Settings → Accounts → Native" now say
  Desktop. Its controls are under the card's **Details**. Delivery routing
  now says "via desktop notification", and when the desktop helper is
  switched off the card says "The desktop link is turned off
  (DAEMON_ENABLED=false)."
- **The Node supervisor starts the Cordis plugin tree**
  ([#1211](https://github.com/seraph-quest/seraph/issues/1211)). The Python backend
  no longer starts a Cordis Node process: the supervisor starts it beside the backend,
  in its own process group, with only `LANG` and `TZ` and the channel to the backend.
  Commands are unchanged. If the plugin tree fails after it started, or the backend loses its Cordis
  session, the backend stops in order (exit 76 or 77) and systemd or you start it
  again. When the backend exits, the supervisor kills the tree and exits with the
  backend's code, so a plugin that hangs never keeps it running. A required plugin that does not start blocks
  Cordis (`required_plugin_start_failed`) and leaves the backend serving management,
  settings and repair, without a restart loop; so does a plugin tree that fails before it
  ever answers (`plugin_tree_not_started`). A closed WebSocket or a cancelled turn
  during a plugin call no longer affects the session.
- **The interfaces, adapters and capability seams move to Cordis at boot**
  ([#1211](https://github.com/seraph-quest/seraph/issues/1211)). Settings, HTTP,
  WebSocket, the observer and channel adapters and the capability seams were moved
  only by an operator. The first start after this release cuts each of them over
  once, with an audit event, when the running plugin tree proves its plugin.
  Without that proof, or with a profile that does not compose the plugin
  (`headless`), a domain stays on its Python owner. Its owner row gets a higher
  epoch, so a durable job that is Unknown and bound to the old epoch stays Unknown
  and is never replayed. If a later start ends with Cordis blocked (for example a
  provider report fails), the backend keeps serving settings and repair, but the
  cut-over cockpit API answers `cordis_boot_proof_missing` until a start proves the
  tree again.
- **The legacy owner is retired**
  ([#1211](https://github.com/seraph-quest/seraph/issues/1211)). Goals, memory,
  artifacts, capabilities, research, source extraction, conversation and
  connections now move to Cordis at boot too, on the same proof; inference
  stays on Python. After its backup, the first start retires the legacy owner:
  the "Roll ... back to legacy" buttons go, the composition API refuses
  `legacy` with 409 `composition_legacy_retired`, and Settings shows the backup.
  If you rolled a domain back to legacy, the retirement waits. That domain keeps
  its legacy path, Settings names it, and the next start tries again once you
  cut it over to Cordis.
- **The old local model settings are ignored** ([ADR-040](./decisions/040-operator-own-model-server.md), [#1452](https://github.com/seraph-quest/seraph/issues/1452)).
  `LOCAL_MODEL`, `LOCAL_LLM_API_KEY`, `LOCAL_LLM_API_BASE`, `LOCAL_RUNTIME_*`,
  `SERAPH_VLM_*` and `LOCAL_VLM_*` no longer do anything. Seraph logs a notice
  naming each one that is still set, and the production preflight lists them
  without failing. To run models on a machine you control, choose **Your own
  server** in Settings → Model. The local runtime card in Settings →
  Diagnostics and the screenshot folder's VLM runtime rows are gone.
- **OpenRouter is retired in Settings → Model**
  ([#1484](https://github.com/seraph-quest/seraph/issues/1484)). The OpenRouter
  setup panel is gone; a configuration you already have stays readable as
  Retired and cannot be re-enabled. Run text on NEAR TEE or your own server.

### Details

- **The Docker backend runs agent commands in the sandbox, as a non-root user**
  ([#1135](https://github.com/seraph-quest/seraph/issues/1135)). `run_command`
  and `start_process` now work in both Compose deployments, in the same
  bubblewrap sandbox as on the native host. They have no internet there.
  - Before each start, a short `backend-<env>-ownership` step gives the data,
    log and lifecycle folders to uid 10001, so files the old image wrote as
    root keep working.
  - Until the AppArmor profile is installed on an AppArmor host, the backend
    still starts, and the two tools answer
    `process_isolation_unavailable:container_apparmor_profile_missing`.
  - If you run the image without our Compose files, give it the same security
    options and run the ownership step yourself; otherwise the tools answer
    `container_sandbox_denied:<host reason>`, and the production preflight
    refuses folders the runtime user does not own (`container_ownership_mismatch`).

  See the [guide section](./12-current-app-guide.md#agent-command-os-sandbox-1103).

## Highlights

- **MCP servers show as accounts**
  ([#1309](https://github.com/seraph-quest/seraph/issues/1309)). Each installed
  MCP server has a card in Settings → Accounts: "Installed. It can't do
  anything until you allow it." with **Turn on**, then **Choose tools**. Add
  a server with **Add an MCP server** there; the add form in Extensions does
  the same. A new server starts off with no tool allowed, so adding it gives
  Seraph nothing. Every tool you allow asks you first, every time, and goes
  through the same MCP approvals and audit as before. Changing a server's
  address clears its allowed tools. A server you added before keeps all its
  tools until you choose tools on its card; the card tells you what changes
  first. See [the guide](./12-current-app-guide.md#connector-sdk-seam-1309).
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
- **Settings → General is shorter, and the Settings redesign is complete**
  ([#1280](https://github.com/seraph-quest/seraph/issues/1280)).
  - Your operator session (who is signed in, when it ends, **Refresh** and
    **Sign out**) is under a closed **Session details** on General.
  - "Policies" is now called **Permissions**. Links to the old Policies
    section still land there.
  - Each permission option says in one plain line what it allows. Full tool
    access now reads "All tools, including shell commands and the vault", and
    Full MCP access reads "Allow MCP tools; High-Risk Approval decides when
    to ask".
  - The Settings footer shows the real Seraph version instead of "v0.1".
  - The tab names are larger, and the Settings window keeps the same height
    on every tab, so it no longer jumps when you switch tabs.
  - On a screen narrower than 640px, the tabs stay in one row that scrolls
    sideways, and the tab you're on is scrolled into view.
- **Fewer mentions of OpenRouter**
  ([#1280](https://github.com/seraph-quest/seraph/issues/1280)). A chat
  timeout (with or without tools), or a reply that stops early, now names where the model runs, such
  as "NEAR took too long to answer. Try again; if it keeps happening, check
  Settings → Model." or "Your own server took too long to answer. Check that
  it is running, then see Settings → Model." If Seraph can't tell which, it
  says "The model" and still points to Settings → Model. When the agent
  times out in the chat window, the reply also says you can rephrase or
  narrow your request. A reply that stops early also says Seraph didn't
  retry on its own. Chat
  without a sign-in says "Sign in to Seraph before you chat." The Background
  jobs card, the capability checks, calendar meeting prep, the research
  dossier, the Work Board's route-block reasons and the proposal and planning
  errors now point to
  Settings → Model instead of naming OpenRouter or the old "Model Fabric"
  section. Error codes are unchanged.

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
- **Screenshots are deleted after analysis by default
  ([#1599](https://github.com/seraph-quest/seraph/issues/1599)).**
  Once semantic screenshot analysis is saved (or a duplicate copy is suppressed
  during a folder scan), Seraph removes the raw image file from disk while
  keeping the observation analysis, digests, and end-of-day reports. Failed or
  blocked screenshots stay on disk, and you can turn cleanup off in
  **Settings → Automation → Screenshot folder → Details** (**Remove screenshots
  after analysis**).

- **Screenshots and memory search can run on your own server** ([ADR-040](./decisions/040-operator-own-model-server.md), [#1452](https://github.com/seraph-quest/seraph/issues/1452)).
  Settings → Model now offers your own server for screenshots and memory
  search too. Memory search waits for one Test, which measures the size of
  your server's vectors; then you start a re-index of your memories into
  your server, after ticking a box that names it. Until that finishes, recall
  uses plain word search. Screenshots ask for schema-checked JSON only after
  your server passes that check; otherwise Seraph checks the answer itself.
  If your server is down, the request fails; nothing goes to NEAR, and there
  is no charge.

- **Buttons, fields and folds look the same in Settings, Home and the
  conversation** ([#1368](https://github.com/seraph-quest/seraph/issues/1368)).
  They are drawn from one small component kit: one main button per place,
  plain secondary and quiet buttons for the rest, labelled fields with their
  help text read aloud, and the same **Details** folds. Settings buttons are no
  longer small uppercase outlines, status dots follow the light and dark
  themes, and the composer's help line is now its description for screen
  readers. Nothing a button does has changed.
- **Goals no longer reads like a terminal** ([#1368](https://github.com/seraph-quest/seraph/issues/1368)).
  A priority's status is a real checkbox instead of "[ ]" / "[x]", and its
  actions say **Inspect**, **Edit** and **Delete** instead of "?", "/" and
  "x"; the priorities modal's **+** is **New goal**. On phones the actions are
  always shown under the title. Priority domains show only the domains that
  hold a priority, or one plain line when none does, instead of five bars at
  0%. Ticking, editing and deleting work as before, and **Delete** still asks
  first.
- **Connections says what's connected** ([#1368](https://github.com/seraph-quest/seraph/issues/1368)).
  The Connections page now opens on a list with one row per connected
  account (Telegram, each calendar and Gmail account, GitHub, Forgejo,
  Moltbook, connectors and the desktop app), each with a status, one plain
  line and **Open in Settings**, which opens that account in Settings →
  Accounts. An account Seraph couldn't check says so; the others still show.
  Permissions, Seraph's presence, the desktop shell with Telegram capture and
  the selected item are now closed folds below the list. Nothing they do has
  changed.

- **Work opens on the board, with one New task menu**
  ([#1368](https://github.com/seraph-quest/seraph/issues/1368)). The eleven
  task buttons above the board are now one **New task** button. Its menu
  lists the kinds of task you can start, each with a plain name and a line
  about what it does, and opens the same form as before; for example
  **Isolated JSON formatter** is now **Tidy up JSON** and **Repository
  repair** is **Fix code in a repository**. A kind that can't start right now
  is shown with the reason. Which kinds are offered, and whether each can
  start, comes from Seraph. The menu works from the keyboard.

### Fixes

- **Workflow runs no longer show another conversation's runs**
  ([#1368](https://github.com/seraph-quest/seraph/issues/1368)). When you
  switch conversations, including by acting on a workflow from triage, the
  Workflow timeline and triage drop the previous conversation's runs and, if
  you had loaded workflow runs, load the new conversation's runs straight away,
  showing "Loading workflow runs…" in place meanwhile. A fresh conversation
  starts with an empty list. If the conversation's runs cannot load, you can
  retry even if workspace history is available. A load still running when
  you switch, or one overtaken by a newer load, no longer replaces what's
  shown. A workflow open in the inspector closes when you switch to a
  conversation that neither ran it nor is its thread. Guardian state offers **Load current
  work** whenever nothing is loaded for the current conversation.

- **Mail: a Verify or Refresh labels result no longer gets replaced right after
  you open the card** ([#1280](https://github.com/seraph-quest/seraph/issues/1280)).
  Opening the Mail card, or switching to another connection, reads that
  connection's saved labels in the background. If that read finished after you
  had pressed **Verify** or **Refresh labels**, its "Cached labels loaded" line
  replaced your result, and after **Refresh labels** its older label list
  replaced the fresh one. That background read now leaves your result alone.

- **Closing a priority right after accepting its programme no longer asks about
  unsaved changes** ([#1378](https://github.com/seraph-quest/seraph/pull/1378)).
  The programme panel told the priority editor its draft was saved one step
  late, so a quick **Cancel** after **Accept** could still ask "Discard unsaved
  changes?". The editor now hears it in the same update that accepts it.

### Internal

- **A red daily determinism run opens an issue, and frontend tests get a stress
  lane** ([#1555](https://github.com/seraph-quest/seraph/issues/1555)). When a
  scheduled run of the daily determinism workflow fails, its last job opens an
  issue titled "Daily determinism run is red" (or comments on the open one)
  with the run, the commit, each failing lane and shard, and the verdict of
  each rerun failed test. A later fully green run comments once that it is
  green again; a person closes the issue. Every lane of a run now tests the
  same commit. Pull requests that add or change frontend test files under
  `frontend/src/` run them 20 times under CPU contention
  (`stress-changed-frontend-tests`), each run a fresh vitest process with no
  retries, stopping at the first failing run.

- **CI runs only the suites a pull request can affect**
  ([#1493](https://github.com/seraph-quest/seraph/issues/1493)). A pull
  request into `develop` (or any branch other than `main`) that changes only
  the interface or the docs no longer runs the backend suites: the 16 backend
  test shards (about 4.5 runner-hours), changed-test stress, the quarantine
  lane, the container sandbox and the determinism check. It runs
  `docs-contract`, `frontend-tests` when the interface changed, and one job
  with the backend tests that read `frontend/` or `docs/` files, listed in
  `backend/tests/cross_area_reads.txt`. A backend-only pull request no longer
  runs `frontend-tests` or `daemon-tests`. Workflow, CI script, deployment,
  dependency and toolchain changes, and any path CI does not recognise, still
  run everything, as do pull requests into `main` and every push to `develop`
  and `main`. Every backend test run checks the list: a test that reads
  `frontend/` or `docs/` without being listed fails and says so.

- **Cordis chat turns run on Seraph's own step executor**
  ([#1108](https://github.com/seraph-quest/seraph/issues/1108), first slice).
  On the Cordis agent-loop owner, chat, onboarding and delegated specialist
  turns no longer call smolagents' `agent.run`: `backend/src/runtime_plugins/step_executor.py`
  drives each step (model call, sequencer decision, tool calls, approval pause,
  cancel, max steps) through the turn. Prompts, model route, tools, frames and
  transcripts are unchanged; a characterization suite compares every model
  input, stream item and tool execution with smolagents' loop. The legacy owner
  still runs smolagents' loop until the legacy owner is retired on the workspace.

- **Component kit** ([#1368](https://github.com/seraph-quest/seraph/issues/1368)):
  `frontend/src/components/ui/` holds `Button`, `Field` (`Input`, `Select`,
  `Textarea`), `Checkbox`, `Pill`, `Card`, `Fold`, `EmptyState` and `LoadState`, with
  unit tests for each. The Settings layout helpers keep their names and props.
  The unused `PixelBorder` component is deleted.

- **Task types endpoint** ([#1368](https://github.com/seraph-quest/seraph/issues/1368)):
  `GET /api/work-board/task-types` is a read-only, authenticated projection
  of the Work Board capability registry (`backend/src/work_board/task_types.py`)
  for the cockpit's **New task** menu. It writes nothing and contacts no
  provider.
- **Paired Mac daemon over Tailscale Serve HTTPS** ([#1600](https://github.com/seraph-quest/seraph/issues/1600)):
  in password-auth mode (`auth_enabled()`), the paired macOS daemon can target
  `https://<node>.<tailnet>.ts.net` (loopback remains supported; local no-login
  mode stays strictly loopback-only) for capture upload, window context,
  `GET /api/settings/screen-analysis`, `GET /api/observer/notifications/next`,
  and notification receipts using its scoped paired-edge credential without cookies or `Origin`. Plain HTTP or
  non-tailnet peers are refused with `daemon_edge_transport_denied`. See
  [Current App Guide](./12-current-app-guide.md#screen-awareness-and-reports)
  and `daemon/README.md`.

### Decisions

None yet.

## Boundaries and validation

Each linked PR carries its own focused validation and review.
