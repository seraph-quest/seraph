---
slug: /status
title: Seraph Development Status
---

# Seraph Development Status

Seraph is an AI guardian that remembers, watches, and acts. This page is the fastest answer to what is real on `develop` right now.

**Document class:** Shipped and Partial implementation inventory.
**Target authority:** [Project Constitution](./00-project-constitution.md).

The detailed inventory below records the existing baseline after the completed
Epic #736 foundation. Some implementations remain transitional while macOS and
Linux remain peer core-host targets. New capabilities remain **Planned** until
merged to `develop` with the required validation receipts.

**Cordis runtime migration: Partial (native Python + Rust composition host Shipped as default under [#1622](https://github.com/seraph-quest/seraph/issues/1622)/[#1671](https://github.com/seraph-quest/seraph/issues/1671); legacy `runtime/cordis/` directory retained for `cordis_legacy` opt-in).**
Per Roadmap Epic [#1622](https://github.com/seraph-quest/seraph/issues/1622), Phase 0 [#1623](https://github.com/seraph-quest/seraph/issues/1623), and ADR-026's 2026-12-20 D3 amendment, Seraph preserves typed services, fenced epochs, explicit dependency declarations, three trust boundaries, and fail-closed pinned trust services while running a **native Python + Rust composition host (`backend/src/runtime_plugins/native_host.py`, `RuntimeCompositionMode.NATIVE` default)** with zero Node.js / `runtime/cordis/dist` requirement on default boot. Setting `SERAPH_RUNTIME_COMPOSITION_MODE=cordis_legacy` — or setting `CORDIS_NODE_PATH` in `manage.sh` without explicitly setting `SERAPH_RUNTIME_COMPOSITION_MODE=native` — selects the legacy Node.js `runtime/cordis` child runtime. On native boot (`#1026`), all transferable non-pinned domains accept `owner_kind="native"` (including forward migration of upgraded `#1211` `LEGACY_RETIRED_SCHEMA` `cordis` rows to `native` at `epoch + 1`, never regressing to `legacy`), turn steps run through the in-process `NativeTurnSequencer` while external RPC turn methods stay blocked, and reviewed connector/profile manifests are copied under `backend/src/connectors/` and `backend/src/runtime_plugins/profile.json` while `runtime/cordis/` remains retained for `cordis_legacy` opt-in.
[ADR-026](./decisions/026-all-plugin-cordis-architecture.md) records the accepted
all-plugin composition target. Parts of it run on `develop` (each entry below
states its own proof limits): the default native Python + Rust composition host
and optional legacy reviewed Cordis child process
(`runtime/cordis`) hosting typed service facades over Python owners (#1007,
#1018), guardian research (#1008), the chat agent loop (#1019; its loop is Seraph's
step executor, not smolagents' `agent.run`, since #1108's first slice; `store_secret` with
per-argument sensitivity sealing, #1096), and presets,
guardian, delegation and Board worker turns (#1020). Each runtime domain
changes owner only through its fenced `RuntimeCompositionState` epoch. The
Python/FastAPI backend remains the parent process and the owner of canonical
state, authority, audit, scheduling and interfaces; A3 ownership of state,
scheduling and interfaces (#1024–#1026) is not complete (#1025 moves the
scheduler and dispatcher lifecycle decision to the owner rows, Shipped). Without Node or a
built `runtime/cordis/dist` package, default `native` mode boots cleanly and only explicit `cordis_legacy` mode blocks. Existing extension and
capability-pack support is separate from this migration.

**Ground-up `@seraph/pixel-ui` cockpit and Tauri 2 cross-platform clients (`#1626`, `#1627`): Partial.**
Per Epic [#1622](https://github.com/seraph-quest/seraph/issues/1622) Phase 3
([#1626](https://github.com/seraph-quest/seraph/issues/1626)) and Phase 4
([#1627](https://github.com/seraph-quest/seraph/issues/1627)), `packages/pixel-ui`
provides a shared 4-view RPG console (`Sanctum`, `Quest Log`, `Codex`, `Armory`)
plus `FloatingHudView` with CSS 9-slice stepped pixel borders, integer-scaled
companion sprites synced to audio RMS, sans-serif body typography, and a true
single-chat thread (`WS /ws/chat` + `WS /ws/voice`). `frontend/` mounts `@seraph/pixel-ui` via `frontend/src/lib/pixelWebBridge.ts`,
retiring `CockpitView.tsx` while keeping `SettingsPanel`, operator auth, and
the `frontend/src/components/cockpit/` modules intact (still actively imported
by 29 files across `frontend/src/components/settings/` — `AutomationCards.test.tsx`,
`CalendarConnectionPanel.tsx`, `MailConnectionPanel.tsx`, `SourceWatchPanel.tsx` —
`frontend/src/hooks/`, `frontend/src/lib/taskAttention.ts`, and
`frontend/src/stores/`, including their tests). Legacy Expo `mobile/` and Python `daemon/` are removed in
favor of `seraph-rs/` (`seraph-daemon`, `seraph-mcp-host`, `seraph-core`, and
Tauri 2 `apps/seraph-app`), which packages `@seraph/pixel-ui` across macOS
(`SeraphMacBridge` `NSPanel` floating HUD, Carbon `HotkeyMonitor`,
`AVAudioEngine`, `WhisperKit` ANE / `SFSpeechRecognizer`), Linux (`cpal` +
global shortcut), and iOS (`SeraphIosBridge.swift` `AVAudioEngine` /
`SFSpeechRecognizer`, `AppIntents` Action Button voice shortcut, local
`UNUserNotificationCenter` check-in reminders, Keychain pairing storage,
Tailscale vs SideStore VPN connectivity banner, and unsigned `.ipa` scripts
keeping `aps-environment` stripped for free-Apple-ID SideStore). All 47 modules in `backend/src/runtime_plugins/` (including `native_host.py`)
remain actively referenced by live backend code (default `native` composition
or explicit `cordis_legacy` mode) and are retained intact pending final
removal of the legacy `runtime/cordis/` directory. Package, frontend, Rust unit/clippy, Mac `.app` smoke, and Xcode
`aarch64-apple-ios-sim` / `aarch64-apple-ios` cross-compilation checks cover
local mechanics; live interactive GUI, Linux desktop GUI execution, physical
iPhone SideStore sideloading, and live end-to-end model turns remain unverified
until operator testing.

**Release 3 architecture & capabilities (D1–D4, [#1671](https://github.com/seraph-quest/seraph/issues/1671), [#1672](https://github.com/seraph-quest/seraph/issues/1672)): Partial.**
The 2026-12-20 architectural amendments (D1–D4) and core capabilities are implemented on `develop` with isolated deterministic tests; each item below states whether it is **Shipped** or **Partial** and names its remaining unwired, external, or hardware boundaries:
- **D1 concurrent remote inference, local GPU preemption, CPU ONNX embeddings & prompt-cache prefix ([ADR-002](./decisions/002-one-gpu-serial-priority-scheduling.md), `#1673`, `#1714` — Shipped):** `CONCURRENT_REMOTE` bounded concurrency (`max_inflight` 1..8, default `4`, dedicated `interactive_reserve` default `1`, per-slot blocked isolation) for `near_tee` remote slots; `SERIAL_LOCAL_GPU` (`max_inflight=1` + cooperative preemption of background jobs for interactive turns, wired across `own_server` and observer paths in `#1714`) for `own_server` single-GPU local servers; opt-in `local_onnx` CPU embedding provider (`CPUExecutionProvider`, `0 MiB` VRAM, `dir_fd` `O_NOFOLLOW` + reviewed SHA-256 verification, deduplicated typed catalog in `#1714`, loud tamper refusal vs clean lexical FTS5 fallback); and cached static-to-volatile chat/WS prompt prefix with `mark_memory_tombstoned` invalidation.
- **D2 packaging, one-line installer, `seraph-app` README & local model pack bootstrapper ([ADR-040](./decisions/040-operator-own-model-server.md), `#1323`, `#1478` README, `#1714` — Partial):** `scripts/install_local.sh` (one-line macOS/Linux installer with atomic `sqlite3.Connection.backup()` pre-upgrade backups, symlink refusal, `--venv-dir` XDG support, and `.env` preservation), `scripts/package_release.py` (deterministic tarball, AppImage `AppRun`, Homebrew `seraph.rb`, optional `.dmg`, `SHA256SUMS.txt`), `seraph-rs/apps/seraph-app/README.md` (Xcode + SideStore free-Apple-ID steps), and the ADR-040 D2 local model pack & `local_onnx` asset bootstrapper (`backend/src/model_fabric/local_model_pack.py`, `backend/src/api/local_model_pack.py`, `LocalModelPackCard.tsx` mounted in `SettingsDrawer.tsx` and `SetupWizardModal.tsx` in `#1714`). Default production catalog manifests carry `ManifestPinStatus.PENDING_REVIEW` (`binary_sha256`/`model_sha256`/`tokenizer_sha256`/`bundle_sha256` set to `None`) and fail closed (`409 manifest_digest_unpinned`) until real upstream digests are reviewed and pinned; live `hdiutil` and physical iPhone SideStore verification remain operator-only.
- **D3 native Python + Rust composition host, MCP schema-drift detection & monolith decomposition ([ADR-026](./decisions/026-all-plugin-cordis-architecture.md), `#1520`, `#1553`, `#1622`, `#1713` — Partial):** `NativeCompositionHost` (`backend/src/runtime_plugins/native_host.py`, `RuntimeCompositionMode.NATIVE` default) eliminates Node.js / `runtime/cordis/dist` on default boot while retaining `seraph-trust` pins, DAG validation, fenced epochs, Tier 2 Rust descriptor projection, and `cordis_legacy` opt-in; `#1553` is complete with canonical SHA-256 MCP tool description/schema rug-pull drift detection + `POST /api/mcp/servers/{name}/tools/{tool_name}/reallow` (`409` TOCTOU guard, wired into `McpConnectorCard.tsx`); `backend/src/memory/repository.py` (`8,278 → 396` LOC) and `backend/src/work_board/dispatcher.py` (`13,359 → 2,634` LOC) were decomposed in `#1696` into `< 3,000`-LOC owners with `-655` mypy errors at that point-in-time snapshot (`6,353 → 5,698`; subsequent `#1520` decompositions / `#1521` removals lowered `scripts/typecheck_baseline.json` further — see the baseline file for the current total). Real per-domain readiness aggregation and connector manifest digest pinning (`#1713`, `b84eb6d0`) are merged on `develop`; physical deletion of the legacy `runtime/cordis/` directory remains deferred pending `cordis_legacy` retirement.
- **D4 NEAR attestation, governed writes, `seraph-mcp-serve`, sandboxed execution, wiki/skills, desktop drivers & standing goals ([ADR-042](./decisions/042-near-deployment-attestation.md), [ADR-044](./decisions/044-session-low-risk-write-grants.md), [ADR-043](./decisions/043-repository-restart-recovery-by-kernel-proof.md) — Partial):**
  - **NEAR D4 attestation & plaintext SSE (`#1472` — Partial):** backend closed default-deny sensitive route classifier, operator-only `allow_outdated_tcb` on non-sensitive text slots (`tee_verified=false` + backend `amber_disclosure` contract field), `NearPinnedGatewayTransport` pre-write SPKI pinning, `AttestedStreamController` incremental plaintext SSE streaming (`StreamVerificationState` `unverified_stream` → `receipt_verified`, retract/quarantine on terminal failure), offline Intel TDX v4 DCAP & NVIDIA NRAS JWS verifiers (`#1819`), and cockpit UI rendering of the amber TCB banner, override toggle, stream verification badges, and retraction suppression (`#1814`: `ModelConfigSection.tsx`, `SanctumView.tsx`, `FloatingHudView.tsx`) are merged on `develop`. On the open `#1472` attestation-wiring branch (not yet merged to `develop`), the fail-closed `O_NOFOLLOW` trust-anchor config loader (`settings.py` + `load_pinned_attestation_verifiers_from_settings`), `direct_chat.py` / `_near_tee_completion_sync` / `_near_tee_stream` / `api/voice.py` attestation wiring, content-free payload sensitivity attestation, and intercepted-transport unit tests are implemented (the 6 real-loopback TLS tests in `test_near_attestation_transport.py` require an environment permitting loopback TCP). Accepted ADR-035 amendment, live Intel PCCS/PCS + NRAS JWKS trust-anchor activation, and E2EE v4 streaming codec remain pending operator/upstream pin review under `#1472`.
  - **Governed Write Bus & `SESSION_LOW_RISK` (`#1683`, `#1675`, `#1717`, `#1719`, partial `#1676` — Partial):** accepted `ADR-044`, `SESSION_LOW_RISK` auto-expiring grants (`LOCAL_UNSENT_DRAFT`, `BOUNDED_LOCAL_NOTE_APPEND`) wired end to end across approvals API, `ApprovalTool`, `ActionApprovalCard.tsx`, and `SanctumView.tsx` (`#1717`), exact-digest `POST /api/approvals/{id}/approve`, Slack/M365 registration, app-level 422 `input` redaction, `QuietHoursPolicy`, and scheduled `connector_triage` background polling (`#1719`, `f5071f00`) are merged on `develop`.
  - **Bidirectional `seraph-mcp-serve` (`#1685`, `#1716`, `#1718` — Partial):** Rust `seraph-mcp-serve` (`stdio` + loopback HTTP with distinct tokens and 4-tool allowlist), pure in-memory constant-time scoped bearer auth, flat local drafts API, and vault startup reload + token API + `manage.sh` launcher (`#1716`) are wired and tested; the previously standalone Slack/Discord bot adapters (`slack_bot.py`, `discord_bot.py`) were deleted in `#1718` as unwired dead code, with live Slack/Discord integrations unimplemented.
  - **Sandboxed `execute_code` & macOS Forwarder (`#1684`, `#1129`, `#1718` — Shipped):** `execute_code` UDS JSON-RPC (`0o700` owner-UID dir + `0o600` UDS + per-run stdin CSPRNG token verified with `hmac.compare_digest` and read-only tool allowlist) and macOS Seatbelt loopback socket forwarder (`LOCAL_PEERPID` + `backend/src/execution/seatbelt_supervisor.py`). The unused `seraph-mcp-host` secret-injecting egress proxy (`egress_proxy.rs`) and unused `CompanionStage` component were deleted in `#1718`.
  - **Entity Wiki, On-Demand & Nightly Judgment Rules & `SKILL.md` Loop (`#1313`, `#1314`, `#1318`, `#1321`, `#1719` — Partial for `#1313` shared-entity 404 disclosure, Shipped for wiki/rollups/consented extraction/rules/skills):** enabled `memory`/`connector_item` fact sources with ORM-hook cascades, owner-scoped Markdown Entity Wiki + Graph (mounted `EntityWikiTab.tsx`), deterministic daily/weekly Entity Wiki summary rollups (`backend/src/memory/entity_wiki_rollups.py`, scheduled `entity_wiki_daily_rollup` and `entity_wiki_weekly_rollup` with `allow_model_inference=False`, `GET /api/memory/wiki/rollups`, `POST /api/memory/wiki/rollups/generate`), operator-consented deterministic extraction endpoint (`POST /api/memory/wiki/extract-proposals` requiring `consented: true`, proposal-only staging), drafted Judgment Rules (`BEGIN IMMEDIATE` CAS, mandatory preview digest, secret scan, explicit accept/edit/reject/revert via `POST /api/memory/dreaming/judgment-rules/draft`), scheduled `nightly_judgment_rules` drafting (`#1719`, `f5071f00`), and trace-to-`SKILL.md` diff/activate loop (mounted `SkillDiffReviewer.tsx`). Proposing a fact still reveals whether a shared `MemoryEntity.id` exists (`404 fact_entity_unavailable` / `fact_object_entity_unavailable`).
  - **Desktop Drivers, P10 Hardening & 2FA Handoff (`#1315`, `#1316`, `#1676`, `#1715` — Partial):** vault create-once HMAC approval secret, real `src/approval/` desktop mint seam + fail-closed destructive preview check, `O_NOFOLLOW`/`fchmod` WAL/SHM tightening, macOS `AXUIElement`/honest fail-closed Linux `AT-SPI2` drivers + P6 mesh `DESKTOP_RPC`, end-to-end desktop control RPC poll/result relay + `seraph-daemon` polling loop (`#1715`), and paired-phone 2FA/CAPTCHA handoff (`auto_solve_attempted=False`, honest `queued_for_phone_poll`). Phone push delivery and live macOS/Linux GUI execution remain unverified.
  - **Standing `/goal` Contracts, ADR-043 Recovery & Live Specialist Teams (`#1063`, `#1108`, `#1322`, `#1720` — Partial):** standing `/goal` contracts with `dir_fd` `O_NOFOLLOW` file gates, `PolicyGatedSubprocessRunner` (Linux `--unshare-net` / macOS Seatbelt), scheduled `standing_goal_driver` loop and `QuestLogView.tsx` Standing Goals card (`#1720`, `c17f7f3a`), `RepoRestartReconciler` under proposed ADR-043 (`POST /api/work-board/tasks/{task_id}/source-recovery`, boot-orphan delegation on `/api/workflows/repo-repair/{job_id}/source-recovery`, startup recovery inside the `with current_task_service():` block before `init_scheduler()`, canonical `WorkBoardTaskInspector.tsx` delegation, clock-free `CLOCK_SEAM_MODULES` compliant, in-transaction pre-commit `dir_fd` stage cleanup; Linux kernel-proof module/process test receipt on `jupyter` `Linux 7.0.0-48-generic x86_64`, `68 passed, 0 failed, 0 skipped` at `d5a378c8`), and live governed `SpecialistTeamRunner` (`DelegationBackedRoleExecutor` via `agent/specialists.py`, `CAPABILITY_EXECUTE` + mutating-role approval gate, mounted `SpecialistTeamPanel.tsx`). Slice 7 (publication restart), slice 8 (live full-service `seraph-host` crash/restart receipt), direct `bwrap` + `WorkBoard` endpoint E2E test, and ADR-043 closing/stage-removal spec reconciliation remain open under `#1063`.
  - **Cancelled evaluation harness retirement (`#1521` — shipped in `v2026.12.4`):** `backend/src/evals/` (6 modules) and cancelled consumer tests (`-55,665` net LOC) are removed with fail-closed `EvalHarnessRetiredError` (`HTTP 410`, `Cache-Control: no-store`) in accordance with the standing [No Evals](./00-project-constitution.md#no-evals-and-provider-free-implementation) boundary.

**Bounded iterative repository work: Partial; original-producer crash recovery: Partial (ADR-043 remains Proposed pending slices 7–8, live full-service crash/restart receipt, and spec reconciliation).**
[ADR-030](./decisions/030-bounded-iterative-repository-work.md) (#1009) ships one
`repository_work` Task per bug or change request, whether the operator supplies the
plan or accepts a reviewed planner proposal. After selected-source consent, up to
three manually approved patch iterations run under the original deadline, call and
iteration limits with Python pytest or Node 24 npm test/build checks (no
original-cost or iteration dollar limit since #1284,
[ADR-037](./decisions/037-no-local-cost-limits.md)). Repository evidence binds
each request record's contact identity, not its charge, so recording the charge
of an unpriced iteration during or after the repair leaves the repair, its stop
and its recovery intact (#1291). Evidence written before that change bound whole
rows: a repair already in flight at upgrade can still stop if its charge is then
recorded, and on a pre-v4 root a producer-recovery retry whose cleanup envelope was
written before the upgrade refuses (`original_producer_orphan_epoch_changed`) after
a charge is recorded. Each run
records a local patch artifact and the actual requested command output. A requested
check that exits non-zero continues into the next bounded iteration without renewing
those limits. Base drift or a dirty live tree blocks before execution; the live tree
is never overwritten.

One original holds the workspace's single repository lane, so a second repository
Task is refused with `repository_execution_busy` until the first closes. A
timed-out, output-truncated or Stop-interrupted check is recorded as a partial with
its logs, never as a check result. Operator Stop then closes it and releases the
lane. After its original cutoff, the original closes by its own deadline cause: on
operator Stop, on the next repository admission, or on the dispatcher tick, with
no live operator session required. Only an unproven process closure stays held:
a lost or still-running original producer, or an Unknown result.
[ADR-043](./decisions/043-repository-restart-recovery-by-kernel-proof.md) kernel-proof
restart reconciliation (`RepoRestartReconciler`, [#1063](https://github.com/seraph-quest/seraph/issues/1063),
[PR #1694](https://github.com/seraph-quest/seraph/pull/1694)) is wired on
`POST /api/work-board/tasks/{task_id}/source-recovery` and boot-orphan delegation
on `/api/workflows/repo-repair/{job_id}/source-recovery` (zero wall-clock
heuristics, `BEGIN IMMEDIATE` CAS, in-transaction pre-commit `dir_fd`
`O_NOFOLLOW` stage cleanup). On `jupyter` (`Linux 7.0.0-48-generic x86_64`,
`d5a378c8`), `test_process_gone.py`, `test_repo_restart_recovery.py`, and
`test_repo_restart_reconciler.py` passed (`68 passed, 0 failed, 0 skipped`,
`11.45s`), verifying kernel-proof `process_gone`/marker/classifier mechanics on
real Linux child processes and mocked-`observe_producer` reconciler delegation;
the legacy `/api/workflows/repo-repair/{job_id}/source-recovery` route retains
HTTP 503 for non-boot-orphan and live-producer cases. ADR-043 remains
**Proposed** pending publication restart (slice 7), live full-service
`seraph-host` `SIGKILL`/restart (slice 8), direct `bwrap` + `WorkBoard`
endpoint HTTP `409` E2E verification, and reconciling `repo_restart_reconciler.py`
closing/stage-removal semantics with ADR-043. New admissions record the
[ADR-032](./decisions/032-repository-crash-recovery-evidence.md) v4 evidence.

Repository command isolation ([#1065](https://github.com/seraph-quest/seraph/issues/1065))
is **Partial**: on hosts where bubblewrap user namespaces work (verified on Ubuntu
26.04 x86_64), repository git/test/build commands run in an OS sandbox with no
network, only the job's stage visible among the operator's files (system files
such as `/etc` and the runtime stay readable, read-only) and per-process
CPU/address-space/file-size/process-count limits (not total memory or disk),
recorded as `isolation_claim=bwrap_userns`. Otherwise the posture says
`isolation_variant=not_isolated` with a reason, the approval begins "NOT
ISOLATED (&lt;reason&gt;):" and the previous limitation applies: the repository's
tests run as the Seraph user, can use the network and read local files
including `~/.ssh` and Seraph's database and vault, and a same-user process that
detaches (for example via `systemd-run --user` or `at`) can outlive "cleanup
proven". `require_isolation` refuses instead. macOS has no sandbox path yet.
Diagnostics redaction is pattern-based, not complete. Approved patches are limited to text
sections on allowed paths: binary, rename, copy, mode, symlink and header-less
sections are rejected by the parent, the worker and git's own numstat and summary.
Publication of an iterative result must equal the base plus the approved input
patch. Each exported diff must name exactly the paths that differ between the
server-captured base and the tested tree. It must also reproduce the tested bytes
when applied to a fresh base copy outside the workspace, so a test that commits or
configures Git textconv cannot misreport its change.

Agent command sandbox ([#1103](https://github.com/seraph-quest/seraph/issues/1103),
[ADR-038](./decisions/038-agent-process-sandbox.md)) is **Partial**. On Linux
hosts where bubblewrap user namespaces work, every `run_command` and
`start_process` runs in an OS sandbox whose workspace is a kernel-enforced
view:

- **DENIED state:** an unopenable placeholder, so interpreter file opens,
  `sed w`, `sed -i` and shell redirection from scripts cannot read or write
  it (a hard-link alias elsewhere blocks the launch). This
  covers `.vault-key`, `seraph.db` and its sidecars, credential-bearing
  settings, `artifacts/mail/private` and the maintenance lock file.
- **READ_ONLY state:** read-only.
- **Read-only levels:** commands cannot create, rename or delete entries at
  the workspace top level, `artifacts/` or `artifacts/mail/`.
- **Network:** both tools run in their session's private agent network
  ([#1130](https://github.com/seraph-quest/seraph/issues/1130) slices 1
  to 3, [ADR-039](./decisions/039-agent-session-network.md)): commands reach
  the session's own servers on `127.0.0.1`, but not Seraph's API, other host
  loopback services, host abstract sockets (X11, D-Bus) or other sessions.
  With `pasta` (package `passt`), `iproute2` and `/dev/net/tun` they reach
  the internet; local, private, CGNAT, link-local (cloud metadata) and
  multicast ranges and this computer's own addresses stay refused by
  `prohibit` routes, and DNS goes only to this computer's resolver through
  pasta's forward. Without them, commands run with no internet and a typed
  `agent_egress_unavailable:<reason>` in the approval and status, never on
  the host network. The operator can allow single local services in
  Settings (slice 3): a port on this computer's loopback (pasta `-T`/`-U`) or
  one local-network host (a `/32` route through pasta); Seraph's own ports
  and the reserved backend and ingress ports are always refused, the entries
  in effect are bound into the posture digest and named in every approval,
  and a real change restarts each live network's pasta at once.

All capabilities are dropped. Outside the workspace a command sees only
read-only `/usr`, `/etc` and the command runtime, a fresh `/proc` and `/dev`,
a private `/tmp` and its worker folder; nothing is bound from agent-writable
state. Detached children end with the command's pid namespace, so
`run_command` can no longer leave a daemon running after it returns. No
startup deadline applies: a launch ends on the guard's report or when bwrap
and the guard are gone. Approved calls are admitted (posture, fence, view
and seam) inside the approval's consuming transaction, so those refusals
leave the approval unconsumed. Every sandbox is forked from one long-lived launcher thread, so it
ends when stopped or with the backend process. Workspace restore, recovery,
rollback and backend shutdown stop every command under a launch fence first;
shutdown does it before the workspace owner lease is released, and no
command inherits a backend descriptor. The `seraph.sandbox.v1` seam check
stays the last step before the child exists.

Hosts without the sandbox, including Windows
(`platform_unsupported`) and a container without the shipped profiles
(`container_apparmor_profile_missing`, `container_sandbox_denied:<host reason>`), are
**blocked**: these tools return
`process_isolation_unavailable:<reason>` before any approval, and there is no
unprotected mode. Every other backend capability runs.
`process_tools.process_sandbox_report()` reports the posture without
blocking; the native host production preflight
([#1138](https://github.com/seraph-quest/seraph/issues/1138)) reads it. The process-tool
`RLIMIT_AS` is now 8 GiB (it was 512 MiB, under which `node` and `npm` could
not start).

Proof and limits:
- the real-bwrap tests are Linux-only and run in CI, where a host that cannot
  provide the sandbox fails them instead of skipping; elsewhere they skip
  with the typed reason, and the blocked-path tests run on every host;
- a pre-existing hard-link alias of a READ_ONLY file stays writable through
  that alias;
- top-level files are bound by inode for the length of a command;
- internet for agent commands is IPv4 only; an address the host gains
  mid-session is blocked from the next launch on, not at once; the real
  pasta tests run in CI and the Debian 12 image with a test-owned stand-in
  internet (no real internet), and pasta under Ubuntu 24.04's AppArmor
  profile and the #1138 native host have no receipt yet; the operator
  allow-list's real-pasta test (an allowed loopback port reaches only that
  port, and a live change takes effect in the same namespace) runs in CI
  and the Debian 12 image; a local-network entry is proven by its route
  only (no packet is sent to a real LAN host), and an entry opens what the
  operator chose to every agent command; Seraph refuses its own, the ingress
  and the frontend dev-server ports but cannot detect another proxy an
  operator runs in front of it, so Settings says not to add one;
- macOS (the Seatbelt adapter,
  [#1129](https://github.com/seraph-quest/seraph/issues/1129)) and the Docker
  backend ([#1135](https://github.com/seraph-quest/seraph/issues/1135)) have
  their own entries below.

Agent commands in the Docker backend
([#1135](https://github.com/seraph-quest/seraph/issues/1135)) are **Shipped**:
the backend image runs as uid/gid 10001 under the vendored seccomp profile
(Docker's default plus the bubblewrap namespace, mount and typed `setns`
calls), `systempaths=unconfined`, `no-new-privileges` and no capabilities;
the `seraph-backend` AppArmor profile is added by `manage.sh` only when it is
loaded, and without it commands answer `container_apparmor_profile_missing`
while the backend runs. A one-shot ownership service hands the writable
mounts to 10001 before every start. Proof and limits: the CI
`container-process-sandbox` job builds and starts the container, migrates a
root-owned tree, and runs the probe, a real command and
`tests/test_process_isolation.py` inside it (skips other than the image's
missing npm and the non-Linux-only test fail it), with and without the AppArmor
profile and under Docker's defaults, on ubuntu-24.04 (AppArmor 4) and
ubuntu-22.04 (AppArmor 3); both jobs first passed in run
[48363683082](https://github.com/seraph-quest/seraph/actions/runs/48363683082)
on PR #1458 (the run itself shows cancelled: a newer push superseded its
other jobs). On Docker Desktop (no AppArmor) the same
checks and a root-image-to-new-image production upgrade were run by hand;
agent commands in the container have no internet (no pasta in the image).

**macOS agent commands: Partial
([#1129](https://github.com/seraph-quest/seraph/issues/1129)).** `run_command`
runs under a Seatbelt (`sandbox-exec`) profile behind the same posture
contract: the same DENIED, READ_ONLY and read-only-level rules with the same
errors, host files outside the workspace and runtime unreadable (`ENOENT`;
any host path can still be tested for existence),
no process listing or reading other processes' arguments, no IP network at
all (every bind and connect `EPERM`; Unix sockets in the workspace or worker
folder only), and teardown that finds double-forked `setsid` children by a
per-launch sandbox token and freezes every member before killing them all.
`start_process` without loopback forwarding is refused with
`process_isolation_unavailable:macos_listeners_not_supported`: Seatbelt
cannot keep a listener on loopback only. The backend-owned
`127.0.0.1` forwarder to Unix sockets in the worker folder
(`backend/src/execution/macos_socket_forwarder.py`, `LOCAL_PEERPID` via
`seatbelt_supervisor.is_member`, `#1684`) is now shipped for callers that
request `forward_loopback=True` with an optional `forward_port` (defaults to
`0`); plain `start_process` without forwarding remains refused. Verified on one Mac
(macOS 26, Apple silicon); CI runs Linux only, so these tests skip there.
Known limits: no memory limit, top-level files matched by path rather than
inode, top-level names of `/` visible, and `sandbox-exec` is deprecated by
Apple.

Native host production ([#1138](https://github.com/seraph-quest/seraph/issues/1138))
is **Shipped** for the mechanics below; no real install or
ingress has been recorded yet. `./manage.sh -e prod host build|preflight|up|run|
down|status|logs|unit` runs the production backend on the host on
`127.0.0.1` behind the operator's same-host HTTPS ingress, with a scrubbed
environment (no `.env.dev`), the built cockpit served by the backend outside
the interface gate, a server-side `https_ingress_required` refusal for `/api`
and `/ws` requests that bypassed the ingress, a native preflight (host
ownership and bind identity, lifecycle directory, free owner lease, ingress
configuration, not in a container, current content-stamped build, Python
runtime; sandbox and Cordis reported as `degraded`, never blocking), stop by
SIGTERM to the server with no deadline, and a printed-only systemd user unit.
Backup, restore and rollback are the existing `-e prod` commands; they refuse
while the native backend holds the owner lease. It is the recommended
production install; Docker is also supported and runs agent commands in the
sandbox (#1135). The preflight's inference receipt now names NEAR TEE
([#1398](https://github.com/seraph-quest/seraph/issues/1398)).

Proof and limits: the launcher, the preflight checks, Compose/native
environment parity, the build stamp, the owner lease (held, and free after its
holder is SIGKILLed), the systemd unit text, the cockpit server and the HTTPS
gate (including uvicorn's loopback-only forwarded-header trust) are covered by
offline tests. `test_native_host_lifecycle_1138.py` also runs the real
`manage.sh` and the real backend in a temporary install, with the ingress
replaced by its forwarded headers: `host build` (with stand-ins for `uv` and
`npm`), preflight, `host up`, the cockpit, sign-in, `/ws/chat`, the refusals
while it runs, `host down`, `backup` (also after `host down --force`, with
writes still in the database log), `restore`, `rollback` and the starts in
between, checking that each brings back the right data. On Linux it runs one
agent command in the sandbox with the running backend's exact environment, and
shows that when a stand-in for the backend that owns the workspace is killed,
its running agent command ends with it and
that `restore` can then take the workspace. Not tried: a real `host build` from
an empty checkout, a real HTTPS ingress, the systemd unit running under systemd
(`systemd-analyze verify` accepts it), and an agent command started by a live
model turn on such an install. On macOS `run_command` runs in the Seatbelt
sandbox and `start_process` is refused (#1129); a launchd file and a remote ingress are not provided.

**Project issues and pull requests to goal tasks: Partial (#1017).** An explicit
sync reads only the connected repository's issues and pull requests: at most 50
items over 3 pages, newest updates first, with no webhooks, comments, reviews or
diffs. Every task, publication and comment reference keeps the exact item
revision and digest. A finding becomes an inert Triage task. The item text is
quoted as untrusted data, and the task gets no execution authority until the
operator accepts it. An accepted change runs as ordinary `repository_work`, and
its tested patch publishes through the existing exact PR publication. One
lineage links the source revision, the task, the repository root, each
iteration's patch digest, the publication and the verified PR.

The publication approval binds the accepted source revision. The item is read
again at prepare, when the approval resumes, and immediately before the first
GitHub write. A changed title, body, state or labels, a closed item, another
repository, a moved base or a changed patch stops the publication before any
GitHub write. Comment activity alone, including Seraph's own prepared comment,
does not. Completed local work is kept. A changed revision needs an explicit
operator acceptance and a fresh approval. Synced items can also be written as
workspace text that an ordinary source watch reads. That watch's verified
packet, bound to the exact snapshot it observed, then prepares a blocker or
review comment through the existing exact GitHub follow-through. The comment
awaits its own approval and is not posted.
Lost connection, repository or credential access blocks new reads and keeps
local artifacts. The status endpoint lists the connection's actual
limitations. Verified with offline local GitHub fixtures and zero
inference/provider spend. Live GitHub usefulness remains
**external-unverified**.

**GitHub activity source for reports: Partial (#1264).** Settings →
GitHub → **GitHub activity for reports** lets the operator check their local
`gh` login, acknowledge that it holds full GitHub access, choose repositories
and enable a read-only source. **Collect now** stores the day's own commits,
pull requests opened/merged/closed and issues opened/closed as provenance rows
with Seraph-built URLs; effective grants show and revoke it. A source left
with an earlier ownership identity (a lost identity, #1270) is visible to
every login of the workspace in neutral form and can be stopped there. Only fixed GET
requests are sent, through `gh api` with a scratch environment and a pinned,
ownership-checked binary. The end-of-day report (scheduled and manual) runs
one collection for its day first, then reads stored rows only: it adds a
fenced `## GitHub activity` prompt section with `[G#]` ids and no URLs (the
prompt is byte-identical when no source exists), asks the model to map goals
to `[G#]`/`SCREEN` evidence, and validates that mapping in code, rolling
sub-goal evidence up to parent goals and removing links from the text. Each
degraded state (not connected, switched off, stopped, blocked, failed,
partial, not collected, unreadable) is one fixed sentence in the report, the
cockpit and the e-mail line. Missing boundaries: reviews and comments are not
collected, it works only where the backend runs directly on the operator's
computer, and with two active ownership identities the report uses only the
most recently enabled source. Verified with a fake `gh` runner, a fake `gh`
executable, a patched model call returning fixed answers, and offline route
and component tests; behaviour with a real `gh` login or a real model is
**external-unverified**.

**Cockpit end-of-day report reader: Partial.** The cockpit **Reports**
section and `GET /api/reports/end-of-day[/{episode_id}]` read stored
end-of-day goal reports only; they cannot generate a report and make no model
or external call. A report whose `analysis_provider` is `blocked:<reason>` is
shown as blocked, not as a report. The mix breakdown is shown only when the
report's archive verifies by path and SHA-256, and so are the GitHub evidence
items and their links (#1264). A report the guardian runtime blocked is
stored and shown as blocked, is never e-mailed, and its scheduler receipt and
report receipt say `blocked` (#1140); a manual report's guardian turn carries
the requesting operator's Root lineage. Missing boundaries: no
cockpit generation and no pagination past 100 reports.
Verified with offline backend route tests and frontend component tests.

**Cordis presets and unattended guardian turns: Partial (#1020, part 1).**
- **Presets:** chat turns name a reviewed preset that both Python and the Cordis
  sequencer check.
- **Guardian turns:** when the guardian owner is cut over, the strategist
  decision, the six scheduled reports and memory consolidation run as
  unattended guardian turns. Each makes today's exact call and settles once
  through the Cordis sequencer, with no tools and no approvals. Its output is
  used only while the turn, its scheduler parent and the epoch are current.
- **Blocked guardian loop:** work stops visibly in Settings, Activity and the
  cockpit, with no fallback. An operator-owned memory flush whose Root was
  revoked (the operator logged out) is a skipped flush, not a guardian block,
  and sends no notification (#1140).
- **Delegation (#1020, part 2):** with the `seraph.delegation.v1#enabled` row on, each specialist runs as
  a durable child turn of the chat turn. It has the same Root, its own reviewed
  preset, depth 1, at most 4 children per turn and the parent's deadline less
  its settlement window. Its receipts are derived into the parent's, and
  cancellation cascades to it.
- **Board worker drafts (part 3):** with the board-workers owner cut over, the
  Mail reply draft and meeting brief run as worker turns admitted before the
  first source read; a runtime refusal is retry-safe and a refused settlement
  adopts nothing (`board_worker_runtime_unavailable`,
  `board_worker_settlement_refused`). Both, like guardian work, refuse a
  running build their owner row does not name, and Settings shows where drafts
  run (#1144).
- **Memory flushes:** a flush inside an operator's turn is admitted under that
  operator's Root.
- **Default cutover:** the boot cutover moves the presets owner first, then
  agent-loop and guardian, then delegation, which needs agent-loop on Cordis,
  then board-workers.
- **Verification:** offline, with scripted completions and denied sockets. The
  strategist call also runs through the real broker and ledger behind an
  intercepted provider boundary.

**Profiled browser interaction: Partial, bounded public-form preparation.**
[ADR-029](./decisions/029-profiled-browser-interactions.md) adds the separate
`browser.interact.v2` HTTPBin public form preparation profile to the current
Python lifecycle. Its bounded offline fill/select/check/radio-click and private
literal preview reuse native jobs, current Root/Goal authority and the existing
browser lane. Source or DOM drift, unknown effects and unverified cleanup block;
submission, imported sessions and arbitrary-site writes remain excluded.
[ADR-034](./decisions/034-selected-desktop-draft-actions.md) (#1014) adds at most
two quarantined public downloads (10 MiB each; PDF, DOCX, XLSX, CSV, text)
verified from their bytes, stored read-only with source metadata and never
executed; uploads are refused before any contact. Selected local desktop text
replacement runs only in the daemon after an exact preview with readback, and
stops on any focus or selection change. Linux AT-SPI reports its actual
readiness; macOS Accessibility and authenticated downloads remain Planned.
Private values are encrypted; redacted action history survives reload without
reopening old work. Linux local Chromium/TCP/SQLite checks prove the named
mechanics with zero inference/provider spend. Business-form usefulness, production
HTTPBin availability and macOS execution remain unverified. The owning
[operator flow](./12-current-app-guide.md#profiled-public-form-preparation-1012)
records bounds, changed-native-boot cleanup after an operator-managed reboot,
and the same-boot lost-owner recovery limit. Physical cleanup preserves the
original unresolved job and effects; it cannot adopt output or retry old work.

The separately implemented **optional Cordis lifecycle host** in
[#1006](https://github.com/seraph-quest/seraph/issues/1006) requires its reviewed
implementation merge before availability is claimed on `develop`. Its
[runtime contract](./12-current-app-guide.md#reviewed-optional-cordis-lifecycle-host)
pins stock Cordis 4.0.0-rc.10, npm 11.8.0 and Node 22.x >=22.12.0 or 24.x, with a
fixed literal profile and restart-only anonymous-pipe process boundary. The
Python backend remains parent and sole existing authority/state/admission owner;
this host supplies lifecycle readiness, not a migrated agent loop or research
capability. Missing Node/build and failed children block only dependent host work;
runtime and settings expose actual plugin/recovery and independent cleanup state.
Explicit status refresh verifies current required-service readiness within four
seconds; cached or failed refreshes show unknown/blocked with historical details
and a last-verified timestamp, never cached Ready.
Focused parser/security/resource and real start/stop/reap checks use no providers
or operator workspace. A managed keyless Linux x64 probe with denied IPv4/IPv6
socket creation establishes only that platform's owned-child lifecycle; native
macOS and later typed-service/research migration are not proven by it.

The **Cordis typed service bridge core** from
[#1007](https://github.com/seraph-quest/seraph/issues/1007) is **Partial**: the
seventeen typed services and 37-method closed inventory exist as forwarding-only
providers, with per-domain `RuntimeCompositionState` ownership epochs fencing
Cordis-bound jobs. Twenty methods have native Python owners: authority, goal
read, task admission/inspection/checkpoint/cancel, the four metadata reads, the
read-artifact-audit journey with explicit `no_learning`, the three #1018
governed methods (including composed Gmail/Calendar bound adapters gated by
capability seams; only `gmail.send_reviewed_reply` has a production caller, and
`_execute_governed` targets `cordis_legacy` only), and, since
[#1064](https://github.com/seraph-quest/seraph/issues/1064) S1, S3, and S4,
`memory.forget`, `memory.applyReviewed`, and `memory.propose`. That forget is an
operator-admitted, irreversible canonical tombstone sealed with its receipt and
audit row in one transaction; applyReviewed accepts or rejects an M5 proposal
and propose creates or replays a source-verified M5 proposal through the
session-pure M5 cores under the same writer (with S5 distinguishing
irreversible tombstones from reversible archives in M6 control receipts,
including native `memory_live_control_propagate_delete_export`). None has a
production caller yet (the cockpit routes stay native). The other seventeen,
including research, conversation/agent-loop
and scheduler, return typed `blocked` results. Memory composition-snapshot
accounting is not shipped. See the
[guide section](./12-current-app-guide.md#cordis-typed-service-bridge-1007).

**Cordis governed capabilities and inference** from
[#1018](https://github.com/seraph-quest/seraph/issues/1018) is **Partial**:
`capabilities.invoke` (adopted read-only native capabilities through
`CapabilityExecutionHost`) and `inference.request` (two canonical Cordis routes
through the shared broker and ledger) have Python owners with sealed results,
bounded Vault-redacted output and job-bound accounting;
`connections.invokeBoundAdapter`
([#1092](https://github.com/seraph-quest/seraph/issues/1092)) composes three
closed Gmail/Calendar operations in `runtime_plugins/bound_adapters.py`
(`gmail.read_message`, `calendar.read_events`, `gmail.send_reviewed_reply`),
gated by `require_operation_seam` as a write-free entry fast-fail
(`governed_services.py`) and authoritatively inside the governed job's
admission insert by `operation_admission_check(operation)`
(`bound_adapters.py`, `mail_seam` / `calendar_seam`, failing closed on
unregistered or ambiguous wiring), then dispatched via
`runtime_plugins/governed_services.py` (`dispatch_governed` -> `dispatch_adapter`,
entered via `execute_native_connection_operation`). Only `gmail.send_reviewed_reply`
has a production caller (`api/mail.py`); `gmail.read_message` and
`calendar.read_events` have no production callers in `backend/src/`.
`_execute_governed` defaults to `host = host or cordis_host` (`cordis_legacy`
opt-in) and fails closed with `native_governed_host_unavailable` when the host
is not admitting, lacks a reviewed composition, or lacks a callable
`request_service` method (such as `NativeCompositionHost`). `api/mail.py`
applies the same guard before approving and forwards `host=active_host` into
`execute_native_connection_operation` (`#1797`). Digests and
non-content metadata (never mail or event text) are sealed in the governed job;
labelled external-untrusted plaintext is handed off once in memory (and Cordis
Gmail control artifacts purge on consent revocation or ended login, never on a
clock). See the
[guide section](./12-current-app-guide.md#cordis-governed-capabilities-and-inference-1018).

**Python-hosted mandatory providers** from
[#1024](https://github.com/seraph-quest/seraph/issues/1024) (A3.1) is
**Partial**: the backend
activates the state, authority, audit and tasks providers before anything else
and aborts startup on any failure; goals, memory and artifacts may degrade to
typed blocks. `get_session` refuses typed once state failed or shutdown began,
and every startup failure releases the workspace lease, engine and MCP. The
`seraph.state.v1` domain joins the composition inventory (one audited row added
only to the exact pre-#1024 18-domain inventory, forward-only: take a host-CLI
backup before upgrading), new bindings are schema 3 under manifest v2 while
schema 1 and 2 bindings decode byte-identically, and state, authority and audit
never move to Cordis. The Cordis state, authority and audit facades are mandatory with fixed
dependencies and only record closed host-to-child provider reports. Verified
locally with temporary state and the real reviewed child; external network and
inference denied. Facade activation: while a `goals`, `memory` or
`artifacts` owner row is Cordis-owned, its provider stays `awaiting_facade`
until the running child's facade answers a host-sent `provider.activate` for
exactly that row (epoch and reviewed digest) in the current boot, and every
dependent callback is checked against that boot's receipt; a deactivated
facade forwards nothing in the child. The pinned trust facades still only
report readiness (operator decision on #1024). An in-process maintenance
handoff takes a workspace backup from the running backend
(`POST /api/runtime/maintenance/backup`, 202; `GET /api/runtime/maintenance`
and `POST /api/runtime/maintenance/abort` report and end a draining step;
shutdown aborts a draining step first): it closes the state gate, drains open
sessions, disposes the engine, checkpoints the WAL and writes the archive under
the owner lease the worker already holds, then reruns the mandatory predicates
and audits the outcome with the gate still closed, reopening it only if they
pass (otherwise it stays `failed`). A Cordis child (re)started during a
window ([#1344](https://github.com/seraph-quest/seraph/issues/1344)) is refused
typed (`provider_handshake_deferred_maintenance`) before it admits anything,
including when its reports predate a window, and is restarted once through
the normal start path when the window ends with the gate open, with fresh
reports and facade receipts for the new boot nonce (verified with the real
reviewed child; no timer or retry loop; not reachable on `develop` until the
child can restart in process). In `cutover.py`, `FACADE_CUTOVER_DOMAINS`
(`seraph.goals.v1`, `seraph.memory.v1`, `seraph.artifacts.v1`) are registered
unconditionally at import time in `R1_DOMAINS` and `PROOF_GATED_DOMAINS`
(`#1211` decision R1) for the `cordis_legacy` branch of `run_boot_cutover`, and
`application.py` invokes `ProviderWorker.activate_facades` again after
`run_boot_cutover` whenever a facade domain receipt contains `"epoch"`. On the
default ADR-026 D3 native boot path (`RuntimeCompositionMode.NATIVE`),
`run_boot_cutover` dispatches to `migrate_cordis_rows_for_native_host`, which
keeps Python-owned domains ready and migrates non-retired, non-pinned
`owner_kind == 'cordis'` rows back to Python-owned rows at a strictly higher
epoch (deferring `native_host_not_admitting`, missing production owner lease,
`LEGACY_RETIRED_SCHEMA` workspaces — emitting a
`runtime_composition_native_migration` audit event per existing
`owner_kind == 'cordis'` row encountered). For `seraph.coach.v1`, native boot
migrates the row to `owner_kind == 'native'` when `seraph-coach` is selected
and `NativeCompositionHost` proves the service (deferring with
`coach_bundle_not_selected` or `native_boot_proof_missing` otherwise); Coach
conversation turns still require `seraph.agent-loop.v1` to be `cordis`-owned
(`backend/src/runtime_plugins/agent_turns.py`,
`backend/src/coach/conversation.py:109`). Partial because default `native` mode keeps these
domains Python-owned on non-retired workspaces (R1 cutover applies only under
explicit `cordis_legacy` opt-in), the pinned trust facades still only report
readiness, and restore and rollback stay with the host CLI against a stopped
backend. See the
[guide section](./12-current-app-guide.md#python-hosted-mandatory-providers-1024).

**Pinned trust domains and composition dump** from
[#1198](https://github.com/seraph-quest/seraph/issues/1198) (ADR-036 slice 1) is
**Partial**: `seraph.tasks.v1` joins state, authority and audit as a pinned
`seraph-trust` domain. Its owner row stays the legacy Python owner; only its
legacy epoch fence may move. One predicate (`runtime_plugins/trust.py`
`is_pinned_domain`) is consulted by the cutover manifest, `transition_domain`,
the operator owner API and the fenced owner CAS; a refused transfer answers
`composition_owner_not_transferable` and the cutover and API paths write a
`runtime_composition_pin_refused` audit row. A read-only composition dump
(declared bundles, domain owners, epochs and owner digests, reviewed Cordis
provider digests, live plugin states, pins, an empty effective patch) is in
`/api/runtime/status` as `composition`, at `GET /api/runtime/composition/dump`,
and offline through `./manage.sh -e dev composition dump`. It is built from an
allow-list of codes and digests and holds no secrets (tested against a
vault-seeded workspace). Partial because the execution guard and operator
authentication pins are still targets (the inference pin arrived with #1211), and
the offline dump reports no live plugin state. See the
[guide section](./12-current-app-guide.md#pinned-trust-domains-and-composition-dump-1198).

**Pinned credential vault** from
[#1199](https://github.com/seraph-quest/seraph/issues/1199) (ADR-036 slice 2) is
**Partial**: the Python provider worker now hosts a mandatory `vault` provider
(after state, authority, audit and tasks; a failure aborts startup typed, for
example `vault_storage_unavailable`) whose predicate checks that the vault key
resolves and that the encrypted `secrets` store is present and readable,
without reading a key name or ciphertext or decrypting anything. It has its own
runtime domain row, `seraph.vault.v1`, pinned in `seraph-trust` with the owner
row frozen at the legacy Python owner like tasks (same predicate, refusal code
and audit row). The row is added to an existing install once by a chained
exact-prefix boot step onto the exact post-#1025 inventory, audited, touching
no secret or key file; stored secrets stay readable with the same key. The
vault is Python-only: no Cordis plugin, service method or child readiness
report. Its dump entry and the provider status carry only codes and digests
(tested against a vault-seeded workspace: no value, key material or key name in
the dump, status, provider reports or logs). Partial because there is still no
`seraph.vault.v1` service seam: vault consumers call the existing
`src/vault` repository directly rather than through the provider, and a failed
vault recheck after startup reports the provider `failed` but does not block
those direct calls. The composition-time validator of §3 (#1204) now refuses any
profile or patch row on the vault domain. Forward-only: an older binary rejects the extra row with
`composition_inventory_invalid`. See the
[guide section](./12-current-app-guide.md#pinned-credential-vault-1199).

**Bundles, named profiles and the patch layer** from
[#1204](https://github.com/seraph-quest/seraph/issues/1204) (A3.3 slice 1 of
[#1026](https://github.com/seraph-quest/seraph/issues/1026), ADR-036 §4/§6) is
**Partial**: `runtime_plugins/profiles.py` holds the reviewed bundle catalogue
(the ten ADR-036 bundles: `seraph-trust`, five core bundles carrying today's
domain rows, four app bundles), the named profiles `local`, `prod` and
`headless`, and a closed patch-row catalogue. Before any provider activates, the
lifespan validates the profile selected by `COMPOSITION_PROFILE` (empty derives
it from `DEPLOYMENT_ENVIRONMENT`, so existing installs boot unchanged as `local`
or `prod`). It also validates the layers in their fixed order (profile bundles,
profile patch, operator patch `<workspace>/composition.patch.json`). It refuses
to boot with a typed reason and a logged fix when one of these holds:
- a profile omits or reorders `seraph-trust`, or drops a core bundle;
- a patch row touches a pinned trust domain, names a security switch (no-login,
  auth, bind host, deployment environment, and the #1206 switches) or carries a
  non-catalogued, non-boolean or (on a disable-only row) `true` value;
- `prod` meets no-login.

The first composition flag is a row: `seraph.scheduler.v1#enabled` (#1206 adds
the rest, below). Its env base layer is retired
([#1337](https://github.com/seraph-quest/seraph/issues/1337)), so only the
patch row turns the scheduler off. A patch value changes actual scheduler
activation (the engine, the lifecycle domain and the status/digest gates). The
composition dump's `profile` (id, source, bundles, digest, patch presence) and
`effective_patch` are now real, live and offline (`./manage.sh -e dev
composition dump` passes the non-secret selection). Bundles are marked
`selected`/`not_selected`. An uncatalogued patch row id is never echoed in the
dump or the boot log. Agent file tools and process-tool path arguments are
denied the patch file; a script the agent runs through the process runtime is
not (the same boundary as `mcp-servers.json`, tracked in #1216).

Partial because:
- bundles select code only by the profile's bundle list and the opt-in row: the
  tree composes the booted profile's scope (#1210/#1211), `headless` leaves the
  `seraph-cockpit` and `seraph-edge` plugins out and the operator patch selects
  `seraph-coach.v1` (#1471); trust and core bundles are always the one reviewed
  `profile.json`;
- no catalogued row adds a reviewed alternative provider (such rows are refused
  `patch_provider_unreviewed`).

**Composition env flags** from
[#1206](https://github.com/seraph-quest/seraph/issues/1206) (A3.3 slice 3) are
**Shipped**. Every composition flag is a catalogued patch row with a typed
schema and a removal issue, and every one of those env flags is now retired:
`SCHEDULER_ENABLED` (#1337), `USE_DELEGATION` (#1338), and the disable-only
`SCREENSHOT_FOLDER_INGEST_ENABLED` (#1339), `SCREENSHOT_OBSERVATION_DIGEST_ENABLED`
(#1340) and `END_OF_DAY_REPORT_ENABLED` (#1341) (a patch can turn those three
off, never on). Each row's readers use only the effective row value (the last
patch layer, else the row default), so a patch row changes the actual jobs,
delegation and settings payload, and no environment value is read.
Every other boolean setting, launcher flag (`DAEMON_ENABLED`, `PROXY_ENABLED`),
direct environment read in `backend/src` and screen-analysis selector is a
classified security switch that stays an environment setting, a classified
non-flag read (credential, path, platform, server process), or a diagnostic. A
guard test fails on an unclassified name; string selectors stay review-only. The env base layer has a removal path (supported, deprecated, retired).
A retired flag that would change behaviour refuses boot with the row to add,
instead of being dropped silently. The composition dump shows the row
catalogue and each row's env source. Every row's env base layer is retired
([#1337](https://github.com/seraph-quest/seraph/issues/1337),
[#1338](https://github.com/seraph-quest/seraph/issues/1338) to
[#1341](https://github.com/seraph-quest/seraph/issues/1341)): a default value is
ignored and audited `composition_env_flag_ignored`, and a non-default value with
no patch row refuses boot with `env_flag_retired` and recovery text that gives
the exact row and patch-file document to write. The deprecated stage stays in
the mechanism for a future flag.

See the
[guide section](./12-current-app-guide.md#bundles-named-profiles-and-the-patch-layer-1204).

**Source inventory** from
[#1205](https://github.com/seraph-quest/seraph/issues/1205) (A3.3 slice 2 of
[#1026](https://github.com/seraph-quest/seraph/issues/1026), design §5) is
**Partial**: `runtime_plugins/inventory.py` accounts for every lifecycle shape
an AST scan of `backend/src` recognises: start/stop owners, lifespan steps,
scheduler jobs, routers and WebSocket endpoints, background tasks, threads
(including executors, timers, `to_thread` and the tracked thread helpers),
subprocess spawns, process hooks and application compositions (#1026: only the
two serving entries compose; a second `compose_application` in one process is
refused, and the operator benchmark routes no longer run eval-harness
scenarios in the serving backend, they report that the proof runs offline). Each finding is in exactly one table. `OWNERS` map a responsibility to an
existing domain row, its A3.3-1 bundle, its provider and whether it is required.
`GAPS` list responsibilities with no plugin owner yet, each with its planned
seam, bundle, reason and owning work. `EXCLUSIONS` hold the composition
bootstrap, pure utilities and test helpers, each with a one-line reason.
`tests/test_source_inventory_1205.py` fails when a scanned owner is in no table,
when a row is stale, or when a row's stated domain, bundle, required flag or
owner contradicts the catalogues. Partial because:
- the inventory only records ownership: it moves no code and changes no
  composition;
- a call reached only dynamically (`getattr`, `importlib`, a stored callable) is
  not seen by the scan;
- the remaining gaps are still unowned (#1208 moved the router, WebSocket and
  request-scoped rows to the interface domains, #1209 the observer and channel
  rows to their optional domains). Every gap cites a tracked
  issue, and none is left: #1211 made `CordisHost` a session on the supervisor's plugin tree. #1327 moved the browser rows to the
  `seraph.browser.v1` capability seam, #1330 the documents rows to
  `seraph.documents.v1`, #1329 the sandbox, process and tool-package rows to
  `seraph.sandbox.v1`, #1328 the repository rows to `seraph.repository.v1`,
  #1331 the MCP rows to `seraph.external-adapters.v1`, #1333 the mail rows
  to `seraph.mail.v1`, #1334 the calendar rows to `seraph.calendar.v1` and
  #1335 the GitHub CLI reader rows to `seraph.github.v1`.

See the
[guide section](./12-current-app-guide.md#source-inventory-1205).

**Passive provider-worker entry** from
[#1207](https://github.com/seraph-quest/seraph/issues/1207) (A3.3 slice 4 of
[#1026](https://github.com/seraph-quest/seraph/issues/1026), design §7 phase 1)
is **Partial**. `python -m src.runtime_plugins.worker` (`runtime_plugins/worker_entry.py`)
runs the #1024 `ProviderWorker` as a passive stdio-framed child:
- it is spawned through `worker_launch()` with a pinned absolute interpreter,
  `-I -B`, a fixed argv and a closed environment. Anything else is refused
  before a setting loads;
- on Linux it is non-dumpable before any secret is read, and it arms
  `PR_SET_PDEATHSIG`. On macOS it watches the parent with kqueue instead;
- it always holds the workspace owner lock and activates the mandatory providers
  first;
- it serves a closed control/ordinary method set with 4 reserved control slots and
  control-first writes;
- it shuts down in the #1024 order on `worker.shutdown`, SIGTERM/SIGINT, stdin EOF
  or parent death, with a fixed exit-code table.

Component tests cover lock ownership, the second-worker refusal (exit 73),
mandatory-first abort (exit 78), closed-env refusals (exit 64) and clean
shutdown on parent loss (exit 71). The `/proc` unreadability test runs only on
Linux. The managed entry (#1210, below) spawns it in serving mode. Since #1211
`create_app()` is a pure factory and only the composition the worker enters
starts services, and the Cordis plugin tree runs in the supervisor, not in a child of the worker.

See the
[guide section](./12-current-app-guide.md#passive-provider-worker-entry-1207).

**Management-only start without the Cordis runtime (in `cordis_legacy` mode)** from
[#1210](https://github.com/seraph-quest/seraph/issues/1210) (A3.3 slice 7 of
[#1026](https://github.com/seraph-quest/seraph/issues/1026)) is **Shipped**. Under `SERAPH_RUNTIME_COMPOSITION_MODE=cordis_legacy` (or when `CORDIS_NODE_PATH` selects legacy mode in `manage.sh`), when the launcher's own check finds no reviewed Node
or no built `runtime/cordis` package, `./manage.sh -e dev local up` and
`./manage.sh -e prod host up|run` start the backend management-only (default `native` mode starts `NativeCompositionHost` directly without requiring Node or `runtime/cordis/dist`). Sign-in,
status, composition repair, consent withdrawal, settings and the vault work with
no provider key. Every other route answers the typed 503
`management_only_<reason>`, WebSockets close with 1013, and no agent service,
scheduled job (except retention), dispatch, adapter or Cordis child starts. This
includes domains rolled back to the legacy owner: they run again at the next full
start. The launcher, `local status`/`host status`, `/api/runtime/status`
(`management_only`) and a cockpit banner that cannot be dismissed name the reason
and the fix. See the
[guide section](./12-current-app-guide.md#management-only-start-1210).

**Managed Node entry** from the same issue
([#1210](https://github.com/seraph-quest/seraph/issues/1210), design §7 phase 2) is
**Partial**. `manage.sh` (local and native host) and both Compose files start a small
Node supervisor whose environment is only `LANG` and `TZ`. It starts exactly one
hardened Python worker, which gets its environment through a pipe Node never reads,
holds the workspace owner lease in every environment and serves the application.
SIGTERM and SIGINT stop it in order, whatever it leaves in its process group is
killed, and a killed supervisor leaves no worker and no lease behind. The Cordis
child composes only the bundles of the booted profile. Tests start the real backend
this way and, on Linux, run the real `manage.sh -e prod host` lifecycle in a
temporary install with no inference configured. Both Compose backends were started,
stopped and restarted once by hand on Docker Desktop. Since #1211 the supervisor starts the Cordis plugin tree as
a second child, joined to the worker by two inherited descriptors; losing the tree ends the worker as well, and the
worker's exit ends the tree. Partial because no
long-running install has used it yet. See the
[guide section](./12-current-app-guide.md#managed-entry-1210).

**Legacy owner retirement** from
[#1211](https://github.com/seraph-quest/seraph/issues/1211) (A3.3 slice 8 of
[#1026](https://github.com/seraph-quest/seraph/issues/1026)) is **Partial**.
Every runtime domain is now either in the cutover manifest or pinned:
`seraph.inference.v1` is pinned to Python, and the other eight domains that had no
entry move to Cordis at boot on that boot's proof. Once per workspace, a process
holding the owner lease takes a verified in-process backup, then raises the SQLite
`user_version` to 901 with one audit event naming the backup, so older releases
refuse the workspace. It refuses (and Seraph still starts) while any domain is
rolled back to legacy or when the backup fails. After it, legacy is no longer a
target and the chat, guardian and draft loops give `legacy_owner_retired` instead
of a legacy turn. The process tree is the Node supervisor, one Python worker and
the plugin tree; nothing outside composition starts a runtime owner. Partial
because the journey's native `local_authored_json` step has run only where the
pinned tool-package profile is supplied, and no operator install has a receipt.
See the [guide section](./12-current-app-guide.md#legacy-owner-retirement-1211).

**Sourced entity facts and Entity Wiki** from
[#1313](https://github.com/seraph-quest/seraph/issues/1313) is **Partial**
(Entity Wiki pages, Knowledge Graph, operator-consented deterministic
extraction endpoint, and scheduled daily/weekly summary rollup archiving are
**Shipped**; shared-entity existence disclosure on `propose_fact` remains). The
canonical store has fact proposals, accepted facts, and one source row per piece
of evidence owned by the stable operator identity. All four `FactSourceKind`
sources (operator statement, conversation message, `memory`, and
`connector_item`) are enabled in `backend/src/memory/facts.py` with
in-transaction ORM-hook cascades when source records are deleted (raw SQL
mutations bypass the ORM hook). `POST /api/memory/wiki/extract-proposals` calls
`extract_facts_from_memory_records` / `extract_facts_from_connector_evidence`
over authoritative owned database records only when `consented: true` is passed
(failing closed with `403 extraction_consent_required` otherwise) and stages
`proposed` proposals only (never auto-accepting). Owner-scoped Markdown Entity
Wiki pages and the Knowledge Graph render in
`packages/pixel-ui/src/components/EntityWikiTab.tsx` via
`backend/src/memory/entity_wiki.py` and `backend/src/api/memory.py`, without
reading shared `MemoryEntity.canonical_name` in rendered output or
`memory_facts_fts` (`#1825`). Deterministic daily (`YYYY-MM-DD`) and weekly
(`YYYY-Www`, ISO week) Markdown summary rollups are generated and archived by
`backend/src/memory/entity_wiki_rollups.py` under
`artifacts/entity-wiki/rollups/{owner_hash}/{daily,weekly}/{period_key}.md`
(`0o700` private dir checks, `dir_fd` + `O_NOFOLLOW`, `0o600` atomic temp-file
rename, SHA-256 `content_digest`, idempotent replay, zero
`MemoryEntity.canonical_name` reads, zero inference), scheduled by
`entity_wiki_daily_rollup` and `entity_wiki_weekly_rollup`
(`allow_model_inference=False`), and exposed via `GET /api/memory/wiki/rollups`
and `POST /api/memory/wiki/rollups/generate`. Proposing a fact still reveals
whether a shared `MemoryEntity.id` exists (`404 fact_entity_unavailable` /
`fact_object_entity_unavailable`). Proposal-route writes (`POST
/api/memory/fact-proposals/{id}/review` and `.../revise`) require separate
acceptance of the exact proposal revision and preview, whereas Entity Wiki
`PATCH` edits (`EntityWikiService.edit_entity_fact`) atomically propose and
accept in one request gated by the active fact's `expected_revision`. See the
[guide section](./12-current-app-guide.md#sourced-entity-facts-1313).

**Optional Coach bundle** from
[#1471](https://github.com/seraph-quest/seraph/issues/1471) is **Partial**.
The operator patch can select the Cordis service `seraph.coach.v1` on managed
restart. Every profile defaults to off.
The canonical inventory records its owner. The composition dump reports
selection, and runtime status checks plugin readiness. The
readiness seam fences access when the bundle is off, the plugin does not
prove readiness, or the canonical state provider is unavailable. The private journal ([#1473](https://github.com/seraph-quest/seraph/issues/1473),
Keel SQLite import removed in [#1598](https://github.com/seraph-quest/seraph/issues/1598))
serves through the selected Coach provider and the authenticated HTTP
projection. The journal includes private record search, drafts, practice,
rhythm, activity, calibration and Trash, with ordinary workspace backup and
restore. The cockpit projection
([#1475](https://github.com/seraph-quest/seraph/issues/1475)) shows Coach only
while the current runtime reports its reviewed owner active. It exposes private
journal search, record revisions, draft actions, Trash, readiness-aware
conversations and seven-day activity. Conversation availability and sealed
model verification come from the backend. Coach check-in preferences and answers
are stored in that same private journal. The managed scheduler stages reminders
through the held-message path. The cockpit and paired daemon use one canonical
handoff slot per kind and day. See the [guide](./12-current-app-guide.md#coach-journal-1473),
the [Coach check-in guide](./12-current-app-guide.md#coach-check-ins-1476) and
[Coach in the cockpit](./12-current-app-guide.md#coach-in-the-cockpit-1475).
The cockpit's Coach types come from a client generated from the backend
contract ([#1519](https://github.com/seraph-quest/seraph/issues/1519)), which
declares every Coach response model and request body.
Coach work evidence ([#1477](https://github.com/seraph-quest/seraph/issues/1477))
uses separate default-off switches per source and attaches source-labeled work
summaries only when a relevant private turn settles. See the
[guide](./12-current-app-guide.md#coach-work-evidence-controls-1477).
The Coach iPhone client ([#1478](https://github.com/seraph-quest/seraph/issues/1478))
pairs through the node pairing store with a Coach-only scope that allows only
its closed list of Coach routes, over Tailscale HTTPS. A pairing is independent
of any browser login: it ends only when it is revoked in the Devices list, the
operator identity is revoked, the sign-in secret changes, or a restore
invalidates its vault credential, each on the next request. Signing out or a
login expiring never ends it, and a phone Coach turn rechecks the pairing at
every step instead of the login. Coach off refuses every phone request but still allows listing and
revoking pairings, and pairing changes are audited. Its API tests and unit tests exist; the check on a physical iPhone is
not done yet. See [Seraph on iPhone](./12-current-app-guide.md#seraph-on-iphone-1478-1627).

**Interface domains** from
[#1208](https://github.com/seraph-quest/seraph/issues/1208) (A3.3 slice 5 of
[#1026](https://github.com/seraph-quest/seraph/issues/1026)) are **Partial**.
Four owner rows are added once, audited, onto the exact post-#1199 inventory:
the pinned `seraph.python-host.v1` (never transferable) and the `seraph-cockpit`
interfaces `seraph.settings.v1`, `seraph.http.v1` and `seraph.websocket.v1`.
The inventory gains an additive `provider` column (decision D2: `owner_kind`,
epochs, digests and job bindings are unchanged); every row is `python` today.
Readiness-only Cordis plugins exist for all four. The three interfaces are in
the cutover manifest after dispatch (settings, then HTTP, then WebSocket), but
since #1211 the boot cutover moves them only on that boot's proof of their
plugin; without it they stay on the legacy Python owner. Every `create_app` route passes through its
interface domain: the booted profile must select `seraph-cockpit`, the owner row
must be ready and, for a Cordis owner, the running child must prove the plugin
on that request. A blocked HTTP route answers the shared typed 503 (`code`,
`automatic_retry`, `recovery_action`, plus `domain`, `state` and `recovery` for
an authenticated request); a blocked WebSocket is accepted and closed with 1013
`interface_blocked`. The cockpit renders both in a banner, and the Cordis
runtime panel (also inside Settings, Diagnostics) can roll Cordis-owned
interfaces back. The settings owner row never closes its routes: every
`/api/settings/*`, `/api/user/*` and `/api/vault/*` route, including the ones
that change settings, onboarding or vault keys, keeps answering whatever that
row says (reported `degraded`); only the `headless` profile closes them, and
that wins over any owner-row or inventory reason. `/health`,
`/api/auth/*` (except ownership `fresh-work`), `/api/runtime/status` and the
composition and maintenance routes are never gated. The `headless` profile
serves no cockpit route. `/api/runtime/status` reports `interface_runtime`.
The existing API, WebSocket and settings suites run through the gate with the
legacy owners active; the Cordis-owned path, its loss, the settings exception,
headless over an unreadable inventory and rollback through the authenticated
composition API have their own tests. When the WebSocket domain stops being
served, every open socket is closed with 1013 `interface_blocked` at its next
receive, after any running turn's final frame
([#1352](https://github.com/seraph-quest/seraph/issues/1352)); the cockpit
shows the banner, and live chat and the work-board stream reconnect only on its
Reconnect or Dismiss action (also after a successful WebSocket-domain
transition, which disconnects the sockets admitted under the old owner). A live operator
owner transition of an interface domain closes admission (typed 503
`interface_owner_draining`; settings keep their floor), waits for every request
and socket admitted before it, and only then moves the row; the wait ends on
completion, the operator's request going away or shutdown, never a timer, and
an abort leaves the row unchanged
([#1353](https://github.com/seraph-quest/seraph/issues/1353)). Partial because:
- the `python-host` plugin only reports readiness: the managed supervisor
  (#1210) starts the worker, not the plugin. Since #1211 `create_app()` is a
  pure factory and the worker composes it;
- a lost plugin tree ends the worker, and so every open WebSocket, rather than
  closing one interface while the rest keeps serving.

See the
[guide section](./12-current-app-guide.md#interface-domains-1208).

**Browser capability seam** from
[#1327](https://github.com/seraph-quest/seraph/issues/1327) (ADR-036 §5, part
of [#1026](https://github.com/seraph-quest/seraph/issues/1026)) is **Partial**.
One optional owner row, `seraph.browser.v1` in `seraph-capabilities`, is added
once, audited, by the additive optional-domain rule
(`ownership.introduce_optional_domains_sync`). That rule adds every missing row
of `OPTIONAL_DOMAIN_INTRODUCTIONS` to any inventory that holds the complete
post-#1208 base and nothing unknown, so seams that land in any order each get
their row. An optional-domain row an operator deletes is re-added (as its
legacy owner, audited) at the next boot. Mandatory domains keep the exact-prefix
chain. Downgrading after the
row exists makes the older binary reject the whole inventory
(`composition_inventory_invalid`). Its Cordis plugin is a readiness-only facade
and `required: false` in `profile.json`. The domain is in the cutover
manifest, and boot moves it only on its own proof (#1211). The generic
`runtime_plugins.capability_seams` gate has four phases: never attached (open,
for CLIs and tests), attaching (closed, from the lifespan's start), attached (decided from the owner row,
the booted bundles and, for a Cordis owner, the child's plugin proof with the
activation's boot nonce) and detached (closed, `runtime_stopped`). It publishes
the block before awaiting any provider hook, so an invalid row or a provider
that fails to start or stop leaves the seam closed, never on its previous
activation. The provider is the profiled-interaction session registry (formerly
two lifespan steps); stopping it refuses new pages before its snapshot.
Activation, deactivation and blocks each write their own audit event, bound to
the owner epoch, digest and a boot-nonce digest. When the seam is not active:
- `/api/browser/*`, `/api/capabilities/browser-interactions/*` and
  `/api/operator/browser-computer-use-control*` answer the shared typed 503,
  except reading or revoking a download and listing, reconciling or closing a
  profiled interaction, which keep serving;
- new browser work is refused with `browser_capability_unavailable` at its
  admitting commit, inside that commit's transaction: the WorkBoard and v2
  routine task-root insert (plus a read-only pre-claim fast-fail), the profiled
  interaction insert, the download request record, Forgejo `prepare`'s guard
  and `execute`'s execution-request writer, Moltbook private `prepare`'s
  connection writer and `execute`'s one-attempt claim, a general-task
  `browse_webpage` step's first child claim (held queued and untouched, a
  no-contact wait, beside the MCP seam's hold), and the browse tools'
  `get_capability_admission` hook (inside an approval's consuming
  transaction; its audit event is written once that writer rolled back). A refusal spends no root, attempt, lease, lane, approval or
  staged input, and is visible (a blocked task, a 503, an `integration_blocked`
  audit event);
- admitted work runs to its end even if the seam closes later: the Chromium
  launch no longer asks the seam.

Chat, settings and management keep answering. `/api/runtime/status` reports
`capability_runtime`. With the default legacy owner nothing changes for the
operator: the same provider runs, and consent, grants, the at-most-once job
ledger and the audit trail are untouched. All 16 browser inventory rows are
`OWNERS` of `seraph.browser.v1`; the pinned transport's blocking lane is an
exclusion because research shares it. Partial because:
- the Cordis plugin only reports readiness; the browser provider stays in Python;
- a Cordis-owned seam whose child restarts stays blocked until an operator
  transition or a restart re-activates it (the #1024 `provider.activate`
  handshake is not extended to capability seams);
- a live owner transition stops the provider, which closes open profiled
  interactions as at shutdown (`runtime_stopped`); it does not wait for them;
- the cockpit's interface banner does not render browser blocks; browser views
  show the 503's code;
- a v2 routine whose browser leaf is refused ends `blocked` with the seam code
  (nothing admitted for the leaf) rather than waiting unchanged.

See the
[guide section](./12-current-app-guide.md#browser-capability-seam-1327).

**Optional adapter interfaces** from
[#1209](https://github.com/seraph-quest/seraph/issues/1209) (A3.3 slice 6 of
[#1026](https://github.com/seraph-quest/seraph/issues/1026)) are **Shipped**.
Two owner rows are added, audited, by the same additive optional-domain rule
(`OPTIONAL_DOMAIN_INTRODUCTIONS`); they are adapters, not capability seams:
`seraph.observer.v1` (`seraph-edge`) and `seraph.channels.v1`
(`seraph-channels`). Their Cordis plugins are readiness-only and
`required: false`, and boot cuts both domains over only on its own proof
(#1211). The observer domain fronts native daemon ingest
(including paired-edge capture ingest under `/api/nodes/edge/`), the
screenshot-folder ingest and analysis jobs, `/api/observer/*` and the
selected-text routes; the channel domain fronts `/api/telegram/*`. Status and
every consent-withdrawal route (Telegram and paired-device revoke, clear and
expire, `POST /api/settings/screen-analysis/disable`) are never gated, by this
gate or the #1208 interface gate. An adapter runs only while its domain is active
(profile bundle, ready owner row, Cordis proof for a Cordis owner) and its own
durable consent is current: the daemon's paired-edge pairing, the
screenshot-folder ingest row (on by default, so a default-on toggle), and
Telegram's pairing and `telegram_transit` consent. Only the screenshot-folder
jobs call `admit()`; Telegram and daemon consent stay enforced by their
existing handlers. The gate is pending from the start of the lifespan and
attached before the scheduler starts, so no tick in the boot window runs an
undecided adapter; a refused tick is recorded once in the #1025 job status
with its fix, not logged per tick. Consent is only read, never granted, so a revocation keeps the
adapter inactive across a restart. A lost Cordis child, a blocked owner row or
an unreadable consent store degrades only that domain or adapter: its routes
answer the shared typed 503 and its jobs skip, while chat, settings, the
scheduler and the cockpit interfaces keep serving. `/api/runtime/status`
reports `adapter_runtime`, and Settings lists each adapter that is not running
with its fix. A screenshot-folder scan that fails or can open or store no image, and an analysis
run in which no image could be analysed, report that adapter `degraded` with its fix
until a later scan works or a screenshot is analysed, and a screenshot folder that does
not exist reports it `inactive`. The #1205 inventory rows for these adapters are owned. Since
#1360 the observer's context refresh and calendar context source run only
while `seraph.observer.v1` is active (otherwise the refresh fails closed,
neutralising every stored snapshot's time, calendar, git and screen data, and
the source returns no events, each recording a
visible `background_job_status` block that the next admitted run clears), and
the calendar source contacts Google only while the calendar seam admits it.
The screen retention job (it only deletes existing data) and the lifespan's
policy-mode loading (skipping it would widen policy to the defaults) are owned
but deliberately not gated; `delete_after_analysis` ([#1599](https://github.com/seraph-quest/seraph/issues/1599),
default `true`, fail-safe `false` on unreadable settings) unlinks non-symlink
raw image files inside the screenshot folder only after semantic analysis is
persisted (and on suppressed folder scan duplicates), keeping observations,
digests, and end-of-day reports intact. The Gmail and Calendar watchers (governed mail
watches and `calendar_scan`) are by design not adapters of `seraph.channels.v1`:
the mail and calendar capability seams admit them. Under `headless` the Cordis
child does not compose the observer plugin (#1210).

See the
[guide section](./12-current-app-guide.md#optional-adapter-interfaces-1209).

**Documents capability seam** from
[#1330](https://github.com/seraph-quest/seraph/issues/1330) (ADR-036 §5,
part of [#1026](https://github.com/seraph-quest/seraph/issues/1026)) is
**Partial**. It is the second seam on the shared #1327 pattern: one optional
`seraph-capabilities` owner row, `seraph.documents.v1`, added once, audited, by
the additive optional-domain rule, and one `CapabilitySeam` registered in
`runtime_plugins/documents.py` with the same four phases, fail-closed refresh,
audit events and `capability_runtime` status entry as the browser seam. Every
documents row of the #1205 source inventory is owned by it (no documents gap
remains). The `read`, `compare` and `render` provider roles stay the unchanged
Python mechanism. The seam uses admission semantics, as the repository seam
does: it decides once, as the last step before the commit that admits the work
(inside that transaction where there is one), so every refusal comes before any
claim, reservation or allowance is spent and nothing is recorded as unknown.
When the seam is not active:
- `/api/documents/*` answers the shared typed 503, except every `GET`, retiring
  a build, deleting a source and reconciling a reader or upload, which keep
  serving;
- `DocumentService.read` refuses inside its admitting writer, before the parser
  attempt, execution deadline or parser writer are spent, and
  `document_compare_native.execute` refuses a fresh compare child before it is
  queued and again inside its claim writer, each with a typed 503
  `documents_capability_unavailable` (its domain, state, reason and fix);
- a compare retry refuses before any read or write, so the single retry
  allowance is never spent;
- a queued `document_build` child is refused inside its claim writer and stays
  queued as a no-contact wait (no claim, fence, capacity or effect).

The `document_prepare`/`document_build` descriptors stay stable, so no general
task's tool-set digest changes and the build preview keeps serving.

Recovery, reap and cleanup never ask the seam, and at-most-once execution,
consent and audit are unchanged. The boot cutover moves the domain only on its own proof (#1211); the
readiness-only Cordis plugin is `required: false`. Partial because:
- the providers still run in Python under either owner; the Cordis plugin only
  decides readiness;
- the seam has no provider hook: `document_service_lifecycle` is entered by
  `runtime_plugins.application.compose_application` (rather than the `/documents`
  router lifespan, so stopping the seam never reaps a running child), and the
  upload-profile probe runs whatever the seam says;
- a live owner transition does not drain a child that is already running (only
  new launches switch);
- admitted work is not interrupted by a later seam loss: a build or compare
  claimed before the seam closed still launches its child and runs to the end;
- the Cordis plugin set is still the one fixed `profile.json`.

See the
[guide section](./12-current-app-guide.md#documents-capability-seam-1330).

**Sandbox, process and tool-package capability seam** from
[#1329](https://github.com/seraph-quest/seraph/issues/1329) (ADR-036 §5, part
of [#1026](https://github.com/seraph-quest/seraph/issues/1026)) is **Partial**.
It reuses the #1327 `capability_seams` gate: one optional owner row,
`seraph.sandbox.v1` in `seraph-capabilities`, added once, audited, by the
additive optional-domain rule; a readiness-only optional Cordis plugin; an
proof-gated manifest entry (#1211). The lifespan closes it at its start and attaches
it after the browser and documents seams. The provider (the process runtime manager, the
`run_command` capture and the tool-package supervisor) holds nothing until a
consumer spawns, so the seam has no start or stop hook. When the seam is not
active, each refusal happens before any child process exists:
- the agent and specialist tool sets withhold `run_command`,
  `start_process` and `execute_code`;
- `execute_code` (#1366) is checked once at its admitting point (inside the
  approval's consuming transaction, else right before the HTTP sandbox
  request); a refusal sends no request and consumes no approval;
- `run_command` and `start_process` (also through capability packs) return
  `Error: sandbox capability is unavailable (<reason>).` before
  `run_owned_argv` or before the log file and child are created;
- WorkBoard tool-package tasks are blocked by the capability preflight with
  `sandbox_capability_unavailable`, the native executor refuses before its claim
  (the job stays queued with no reservation, a proven pre-launch state), and
  `tool_package_runner.execute` refuses before the supervisor `Popen`. If the
  seam closes after the claim, that refusal (`SupervisorNotStarted`) is
  resolved under the same lease and fence: the process intent is marked not
  started, a `tool-package:cleanup` checkpoint with `launch_attempted: false`
  binds the reservation, and the job fails with
  `sandbox_capability_unavailable`, so cleanup is proven and package capacity
  is released.

Listing, reading, stopping and session cleanup of running processes, and the
tool-package supervisor's reap and cleanup readback, are never gated, so a lost
seam orphans no child. With the default legacy owner nothing changes for the
operator: approvals, consent, the at-most-once job ledger and the audit trail
are untouched. All 13 sandbox inventory rows (since #1103 they include the OS
sandbox's launcher thread, its spawn site and probe, and the shutdown stop)
and the seam's lifespan steps are `OWNERS` of `seraph.sandbox.v1`. Partial because:
- the Cordis plugin only reports readiness; the provider stays in Python;
- `run_owned_argv` itself is not gated, because the GitHub CLI reader (#1335)
  shares it; its `run_command` caller is;
- `execute_code` (the HTTP code sandbox) is admitted by the seam (#1366), but
  the snekbox service itself is started by the compose stack, not the seam.

See the
[guide section](./12-current-app-guide.md#sandbox-process-and-tool-package-seam-1329).

**Repository-work capability seam** from
[#1328](https://github.com/seraph-quest/seraph/issues/1328) (ADR-036 §5, part
of [#1026](https://github.com/seraph-quest/seraph/issues/1026)) is **Partial**.
One optional owner row, `seraph.repository.v1` in `seraph-capabilities`, is
added once, audited, by the same additive optional-domain rule as the browser
seam (`OPTIONAL_DOMAIN_INTRODUCTIONS`, `introduced_by: "1328"`). Its Cordis
plugin is a readiness-only facade, optional in `profile.json`; the domain is in
the cutover manifest and proof-gated (#1211). It reuses the generic
`runtime_plugins.capability_seams` gate (`repository_seam`), attached after
browser, documents and sandbox (the #1331 MCP, #1333 mail, #1334 calendar and
#1335 GitHub seams attach after it); the optional-domain order is browser,
observer, channels, documents, sandbox, repository, external-adapters, mail,
calendar, github. The provider is the retained
Python repository runtime (repo supervisor, sandbox executors, iteration
execution, repair proposals, source publication and their recovery), which has
no process-lifetime start or stop, so the seam has no provider hook.

The seam decides **admission**. Each owner checks it at entry and again as the
last step before the admitting commit, inside its transaction where it has one:
the iteration's approval compare-and-set and the consent commit run it inside their own writer transaction; the repo-change and legacy repair resumes and publication `execute` run it immediately before an awaited `resume_approved_job` or `claim_job`, and WorkBoard recovery immediately before its awaited `queue_job`/`claim_job`, so those checks are not inside the commit's transaction. A refusal at any of these comes before any claim,
reservation, approval use, provider contact, process or GitHub write, and the
work stays resumable. Work past its admitting commit runs to its own end even
if the seam closes later: a lost seam never spends an approval, quarantines a
lane, holds capacity or leaves `unknown_external_effect`. When the seam is not
active:
- `POST` repo-repair `code-egress-consent` and `resume`, repo-change `preview`
  and `resume`, and repo-publication `prepare` and `execute` answer the shared
  typed 503; reading a job, its source preview or patch, cancel, retry
  bookkeeping, source recovery, restart recovery, reconcile and capacity close
  keep serving;
- the `repository_work` tool is not offered, and General Task creation and
  planning refuse with `repository_capability_unavailable` (503);
- a native repository child returns blocked before its claim;
- WorkBoard `engineering.repo-repair.v1` admission returns blocked with no
  root; a linked root is decided right before each claim and waits queued and
  untouched (no claim, reservation or approval use) until the seam returns,
  then the same root and approval re-dispatch; `engineering.repo-change.v1`
  returns blocked before its preview admits a job;
- iteration consent is refused inside its consent writer; iteration execution
  at entry, before the child wait is woken, before the lane is reserved and
  inside the approval compare-and-set's writer, with the approval unconsumed;
- a repo-change resume and the legacy repair resume refuse right before
  `resume_approved_job`; publication `execute` right before the approval is
  consumed and right before its claim; publication `prepare` and the native
  software-engineering fixture at entry;
- a sandbox job carries `repository_seam_admitted` from its owner; an
  unadmitted job is refused with the typed `RepositoryCapabilityRefused`
  (blocked terminal status, before any container, stage or supervisor), which
  a repo-change records as `blocked` with `retry_or_cancel`. No current owner
  launches an unadmitted job.

Chat, settings, `/api/settings/repo-sandbox` and management keep answering;
`/api/runtime/status` reports the seam under `capability_runtime`. With the
default legacy owner nothing changes for the operator: consent, grants,
approvals, the at-most-once job ledger and the audit trail are untouched. All 31
former `#1328` inventory gap rows are `OWNERS` of `seraph.repository.v1`, plus
its three lifespan steps. Partial because:
- the Cordis plugin only reports readiness; the repository provider stays in
  Python;
- a Cordis-owned seam whose child restarts stays blocked until an operator
  transition or a restart re-activates it;
- the seam gates admission only: work past its admitting commit (a claimed
  WorkBoard root, a committed iteration intent, a claimed publication) is not
  interrupted by a later seam loss. That includes an already-running repair
  root whose lease expired: recovery re-enters it while the seam is down, as
  admitted work;
- a check that runs just before an awaited commit rather than inside its
  transaction leaves a window of that one await;
- the cockpit does not render repository blocks beyond the 503's code.

See the
[guide section](./12-current-app-guide.md#repository-work-capability-seam-1328).

**MCP external-adapter seam** from
[#1331](https://github.com/seraph-quest/seraph/issues/1331) (ADR-036 §5,
part of [#1026](https://github.com/seraph-quest/seraph/issues/1026)) is
**Partial**. It is a `seraph-capabilities` seam on the shared #1327 pattern:
one optional owner row, `seraph.external-adapters.v1`, added once, audited, by
the additive optional-domain rule, and one seam registered in
`runtime_plugins/external_adapters.py` with the same phases, fail-closed
refresh, audit events and `capability_runtime` entry (roles `connect`, `call`;
configured, connected and deferred server counts). Every MCP row of the #1205
source inventory is owned by it (no MCP gap remains). MCP servers stay in
ADR-026's external-adapter trust tier; the seam grants no authority. It uses
admission semantics: it decides once, as the last step before the commit that
admits the work, inside that transaction where there is one. When the seam is
not active:
- `/api/mcp/*` answers the shared typed 503, except listing, header validation,
  update (disabling only disconnects; a reconnect an edit triggers is deferred
  by `connect`) and removal, which contact no server; the two connection tests
  (MCP and extension connector) refuse with the same typed 503 just before
  their probe contacts the server;
- a managed MCP connector's source operations: an evidence read refuses right
  before its MCP call (`/api/capabilities/source-evidence` answers the typed
  503), a source mutation is refused inside its approval's consuming
  transaction (its approval stays unconsumed), and the source inventory reports
  those operations not executable (`capability_unavailable`);
- the capability overview reports enabled MCP servers as blocked with
  `capability_unavailable`;
- the agent and specialist tool lists offer no MCP tool;
- a new MCP session (`MCPManager.connect`) is refused before endpoint policy,
  credential resolution or any contact; the server shows `blocked` with the fix
  and is connected once the seam serves again (at boot the config loads with
  every connection deferred until the seam attaches, without audit noise);
- an MCP tool call without an approval is refused at its wrapper, before the
  call; one with an approval is refused inside the `consume_approved`
  transaction, so the approval stays approved and unconsumed. A workflow step
  that calls an MCP tool is admitted the same way, step by step, so a seam that
  closes mid-run fails that step cleanly;
- a fresh WorkBoard general-task MCP step is held inside its claim writer: the
  child stays queued (no attempt, fence, lease or effect) and its parent keeps
  its native wait, never Unknown.

Partial because:
- the provider still runs in Python under either owner; the Cordis plugin only
  decides readiness;
- existing MCP sessions are not torn down when the seam closes (an admitted call
  may be in flight), nor by an extension rollback while it is closed; only new
  connections and calls are refused, and shutdown still disconnects every
  client;
- deferred servers reconnect on a refresh or on the next open `evaluate`
  (event-driven, scheduled on the event loop, where it may run while another
  coroutine's transaction is open), not when nothing asks the seam;
  the handshakes run synchronously on the event loop, as the existing MCP routes
  and boot load already do;
- admitted work runs to the end: a WorkBoard MCP step claimed before the seam
  closed still waits for, consumes its approval and calls the server;
- the WorkBoard MCP task descriptors are not withheld (that would turn an
  admitted step into Unknown); the claim holds instead;
- the Cordis plugin set is still the one fixed `profile.json`.

See the
[guide section](./12-current-app-guide.md#mcp-external-adapter-seam-1331).

**Mail capability seam** from
[#1333](https://github.com/seraph-quest/seraph/issues/1333) (ADR-036 §5,
part of [#1026](https://github.com/seraph-quest/seraph/issues/1026)) is
**Partial**. One optional `seraph-capabilities` owner row, `seraph.mail.v1`,
added once, audited, by the additive optional-domain rule, and one
`CapabilitySeam` in `runtime_plugins/mail_seam.py` on the shared pattern. All
eight mail rows of the #1205 source inventory (the Gmail source control and the
exact-reply runtime) are owned by it; no mail gap remains. The `read` and
`reply` providers stay the unchanged Python mechanism. The seam decides once, as
the last step before the admitting commit and inside its transaction: the
durable job's admission insert for source reads, pair verification, preview and
observation; the send attempt's paused -> queued transition for a send (a
refusal leaves the reply paused and approved, with no lease or contact); and the
governed job's admission insert for Cordis `gmail.*` operations. There is no
separate mail outbox: once queued, the pre-send reads, the send-once intent and
the Gmail POST run to the end, and nothing is checked between them. When the
seam is not active:
- the Gmail-contacting `/api/capabilities/mail/*` routes answer the shared typed
  503; reads, setup, consent, approval decision, cancel, revocation and the
  routes other domains own keep serving;
- new mail work is refused with a typed 503 `mail_capability_unavailable` before
  any job, lease, approval use, intent or Gmail contact; an exact replay of
  admitted work still answers.

Consent, exact approvals, at-most-once execution and audit are unchanged. The
boot cutover moves the domain only on its own proof (#1211); the readiness-only Cordis plugin is
`required: false`. Partial because:
- the providers still run in Python under either owner; the Cordis plugin only
  decides readiness;
- admitted work is not interrupted by a later seam loss;
- a read-only observation of an in-doubt send is new work, so it waits until
  the seam is active again (the unknown effect stays recorded meanwhile);
- the WorkBoard reply draft preparation, the governed Gmail metadata watch scan
  and Gmail connection sync keep their own domains' owners; since #1367 each is
  admitted by this seam at its own admitting commit (the job insert, the
  occurrence's reserve-and-claim transaction, the sync root insert), with a
  visible refusal that spends nothing. One residual race remains: on the
  communications path, a seam that closes after a source is published (past
  the pre-publication fast-fail) is refused in the admission guard but closes
  that source as `source_preparation_failed` without re-running it. Reading a
  synchronized item and the end-of-day report email (SMTP) are not gated;
- the Cordis plugin set is still the one fixed `profile.json`.

See the
[guide section](./12-current-app-guide.md#mail-capability-seam-1333).

**Calendar capability seam** from
[#1334](https://github.com/seraph-quest/seraph/issues/1334) (ADR-036 §5,
part of [#1026](https://github.com/seraph-quest/seraph/issues/1026)) is
**Partial**. One optional `seraph-capabilities` owner row,
`seraph.calendar.v1`, added once, audited, by the additive optional-domain rule
(after mail; only the #1335 GitHub seam follows), and one `CapabilitySeam` in
`runtime_plugins/calendar_seam.py` on the shared pattern. All eight calendar
rows of the #1205 source inventory (the Calendar controls and the exact
reschedule runtime) are owned by it; no calendar gap remains. The `control`,
`read` and `reschedule` providers stay the unchanged Python mechanism. The seam
decides once, as the last step before the admitting commit and inside its
transaction: the durable job's admission insert for a connection verification,
a calendar connection sync, pair verification, preview and observation; the
write attempt's paused -> queued transition for a reschedule write (a refusal
leaves the operation paused and approved, with no lease or contact); and the
governed job's admission insert for the Cordis `calendar.read_events`
operation. The consented event-list read has no admitting commit, so its route
gate is its one check, before any provider contact. Once queued, the pre-write
reads, the write-once intent and the conditional Google PATCH run to the end,
and nothing is checked between them. When the seam is not active:
- the Google-contacting `/api/calendar/*` and
  `/api/capabilities/calendar/*` routes answer the shared typed 503; inspection,
  setup, consent, approval decision, cancel, revocation and the routes other
  domains own keep serving;
- new calendar work is refused with a typed 503
  `calendar_capability_unavailable` before any job, lease, approval use, intent
  or Google contact; an exact replay of admitted work still answers.

Consent, exact approvals, at-most-once execution and audit are unchanged. The
boot cutover moves the domain only on its own proof (#1211); the readiness-only Cordis plugin is
`required: false`. Partial because:
- the providers still run in Python under either owner; the Cordis plugin only
  decides readiness;
- admitted work is not interrupted by a later seam loss;
- a read-only observation of an in-doubt write is new work, so it waits until
  the seam is active again (the unknown effect stays recorded meanwhile);
- the WorkBoard meeting-prep source read (`seraph.dispatch.v1`) and the
  governed due-event observation (`seraph.scheduler.v1`) keep their owners;
  since #1385 each is admitted by this seam at its own admitting commit (the
  job insert, the occurrence's reserve-and-claim transaction), with a visible
  refusal that spends nothing (the same communications-path residual race as
  mail applies). The observer's calendar context source (read by
  `calendar_scan` through the context refresh) keeps its observer owner and,
  since #1360, contacts Google only while this seam admits it;
- the Cordis plugin set is still the one fixed `profile.json`.

See the
[guide section](./12-current-app-guide.md#calendar-capability-seam-1334).

**GitHub execution capability seam** from
[#1335](https://github.com/seraph-quest/seraph/issues/1335) (ADR-036 §5,
part of [#1026](https://github.com/seraph-quest/seraph/issues/1026)) is
**Partial**. One optional `seraph-capabilities` owner row, `seraph.github.v1`,
added once, audited, by the additive optional-domain rule (last in the optional
order), and one `CapabilitySeam` in `runtime_plugins/github_seam.py` on the
shared pattern. Both GitHub CLI reader rows of the #1205 source inventory are
owned by it; no GitHub gap remains. Its boundary is Seraph's own GitHub API and
CLI work that is not repository work, in three provider roles that stay the
unchanged Python mechanism: `activity` (the local `gh` activity reader's login
check, enable and daily collection), `source` (the read-only GitHub issue/PR
source sync and a response's item re-read) and `publication` (follow-through
issue and comment writes, from the cockpit, a WorkBoard task, a guardian routine
or a project-source response). Repository publication (branch, git objects,
ready PR) stays with `seraph.repository.v1` and MCP GitHub servers with
`seraph.external-adapters.v1`, so nothing is gated twice; the GitHub connection,
its consent and revocation never contact GitHub and stay ungated. Seraph has no
GitHub webhook receiver or sync service. The seam decides once, as the last step
before the admitting commit and inside its transaction where there is one: the
activity run-row insert for a collection; the durable job's admission insert for
a publication `prepare`; and the approval-consuming awaiting_approval -> queued
transition for a publication `execute` (a refusal rolls back the approval
consumption with it, so the approval stays approved and unspent with no lease,
reservation, intent or contact). The login check, enable, source sync and item
re-read admit nothing durable before their GitHub read and are refused at
entry, before any `gh` start or request. A WorkBoard GitHub task's first
admission and a routine's publication step (decided read-only before the parent
is reclaimed, so a refusal spends none of its attempts; an adoption of an
already-admitted publication is not refused) fast-fail before admitting their
own work. The approval of a GitHub publication is consumed only
through that seam-admitted transition: the job ledger refuses any other
awaiting_approval -> queued transition of a `github_followthrough_v1` job, and
the generic workflow controls refuse the kind (as Forgejo's). When the seam is
not active:
- the GitHub-contacting activity, project-source and follow-through routes
  answer the shared typed 503; reads, the activity revoke and stop, findings,
  watch views, cancel, capacity close and reconcile keep serving;
- new GitHub work is refused with a typed 503 `github_capability_unavailable`
  before any run row, job, approval use, reservation, `gh` start or GitHub
  contact; an exact replay of admitted work still answers; the end-of-day report
  names a refused collection as a limitation and uses stored rows.

Consent, exact approvals, at-most-once execution and audit are unchanged. The
boot cutover moves the domain only on its own proof (#1211); the readiness-only Cordis plugin is
`required: false`. Partial because:
- the providers still run in Python under either owner; the Cordis plugin only
  decides readiness;
- admitted work is not interrupted by a later seam loss: an admitted collection
  keeps reading and an admitted publication still sends and reads back;
- reconcile and capacity close read GitHub back for an already-recorded effect
  and stay open as recovery;
- a guardian routine invocation that is already admitted treats a not yet
  admitted publication as new GitHub work: while the seam is down that step is
  refused (`github_capability_unavailable`) before the parent is reclaimed, with
  nothing written, and the invocation waits unchanged until the seam is active;
- the Cordis plugin set is still the one fixed `profile.json`.

See the
[guide section](./12-current-app-guide.md#github-execution-capability-seam-1335).

**Connector SDK seam** from
[#1309](https://github.com/seraph-quest/seraph/issues/1309) (ADR-036 §5) is
**Partial** (slices 1 to 6 of 7). Partial because no native connector
provider is reviewed yet and the migration of the existing connectors (slice
7) is Planned. One optional `seraph-capabilities` owner row,
`seraph.connectors.v1` (additive optional-domain rule, last in the optional
order), a readiness-only `required: false` Cordis plugin whose closed config
maps reviewed connector ids to manifest digests, the closed
`seraph-connector-manifest.v1` validator, the composition refusals
(`connector_manifest_missing`, `connector_manifest_invalid`,
`connector_manifest_changed`, and the patch-row refusal for a connector with no
reviewed manifest) and a secret-free `connectors` dump block. Slice 2 adds the `ConnectorConnection` table
(vault references only), the provider-scoped credential handle (manifest
egress hosts only; re-checks the connection and reads the credential in one
transaction before each call), PKCE connect with no timer on the login, and
audited Disconnect that stops the next call, including the next page of a
read in progress; proven on fakes only, with no route or UI. Slice 3 adds
read grants with no expiry (`ConnectorGrant`), the read runner admitted through
`admit_job` with the seam as the last step inside the admitting transaction
(every refusal leaves no rows and makes no contact), and evidence with
provenance and dedupe (`ConnectorEvidence`, text and an HMAC digest under a
per-connection data key, items held to the admitted selectors); a read's
validity follows its owner and fencing token, never the lease's wall clock;
Disconnect revokes the connection's grants, shreds the data key and purges
evidence text, keeping provenance. Slice 4 adds local drafts, exact approval
bound to the payload digest (consumed in the transaction that admits the send,
with the seam as its last step; a refusal spends nothing), the send-once intent
in the job ledger (no outbox table), one fenced contact that Disconnect, a
grant revoke or a takeover stops before it leaves, and an explicit unknown
effect resolved by one `effect_readback` read, never by a resend. Slice 5 adds
the `/api/connectors/*` routes and the generic Accounts card with the design §6
copy: approval through the existing approve route with the digest of the
exact payload the card showed, an operator "check again" readback or audited
"it was / wasn't sent" verdict for an unknown send (never a resend), plain
"Not sent." lines, stopping a running read before its next call, and
manifest `target_fields` that bind a send's target to the grant. Proven on
fakes only, including a send that ends `not_sent` when the provider refuses
the token refresh at dispatch. Slice 6 adds the MCP-backed connector card: an
installed MCP server shows in Settings → Accounts with a generated
`provider_kind: mcp` manifest (no egress, scopes or readback; every tool is a
send). **Add an MCP server** on Accounts, and the Extensions add form, add a
server off with an empty allow list and nothing else: no grant, approval or
vault row and no change to the agent's tools. Turning it on and choosing tools
go through the existing MCP manager; every allowed tool asks first, every
time, a tool taken off the card is refused at its next call, a URL change
empties the list, and every call stays on the external-adapters seam with its
approvals and audit. The allow list lives in the MCP server entry rather than
in grant rows (a deviation from design §5 the lead accepted); #1553 shows each
card-managed server's allow list and its persisted revision in the Permissions
view, the revision stored in the server's JSON config entry so it survives
restarts. The generic SDK
card list stays empty until a native provider is reviewed (Slack #1310,
Microsoft 365 #1311). Moving Gmail, Calendar, GitHub and Forgejo
onto the SDK is **Planned**: the written plan (steps M1 to M5) is the
[connector SDK migration plan](./connector-sdk-migration-plan.md), carried out in [#1553](https://github.com/seraph-quest/seraph/issues/1553). See the
[guide section](./12-current-app-guide.md#connector-sdk-seam-1309).

**Scheduler and dispatcher lifecycle** from
[#1025](https://github.com/seraph-quest/seraph/issues/1025) (A3.2) is
**Shipped**: the one Python scheduler and the WorkBoard
dispatcher run only while their owner rows (`seraph.scheduler.v1`, new
`seraph.dispatch.v1`) are ready at an epoch and, once cut over to Cordis (at
boot only on the running reviewed child's proof; otherwise they stay on the
identical legacy owner), while that child proves the domain's plugin.
Retention and cleanup jobs are exempt. Timers keep their phase and a
non-active domain refuses ticks at entry with a visible block; stale epochs
are fenced inside the run, occurrence and board transactions and inside each
`run_pass` maintenance step's own write transactions; deactivation drains
within the original bounds, then stops leftover attempts through their own
cleanup and `cancel_job_tree`, and never flips the owner while cleanup is
unproven; live operator transitions drain at E before the flip; shutdown is
bounded and closes admission first. Per-job and per-domain status is the
durable `background_job_status` table (monotonic in the epoch, one claimed
notification per blocked transition; the #1020 JSON status file is folded in
and removed). Settings and the cockpit banner render the scheduler and
dispatch domains. `seraph.dispatch.v1` is added once to the exact post-#1024
inventory, forward-only. Verified with temporary state, races on a real
governed occurrence and a real board claim, and the real reviewed child for
cutover (including a pending approval); external transport and inference
denied. Under a controlled clock, ready-job priority holds and nothing
starves, both when capacity is freed by settling a running task and when the
operator cancels it through the real cancel path (#1348): a GoalSnapshot run
admitted by the real dispatcher pass is cancelled through
`WorkBoardDispatcher.cancel_task`, which stops the in-flight tick and cancels
the durable tree, and the next tick claims the waiting tasks in priority
order. The proof uses the local GoalSnapshot capability only; operator cancel
for other capabilities rests on their own cleanup tests and the #1171 drain
tests. Documented limits (not blockers): an older
binary rejects an inventory with `seraph.dispatch.v1` (downgrade needs the
pre-upgrade backup), and the blocked notification is claimed in the status
transaction and delivered after commit rather than written in the native
outbox's transaction. See the
[guide section](./12-current-app-guide.md#scheduler-and-dispatcher-lifecycle-1025).

**Cordis guardian research** from
[#1008](https://github.com/seraph-quest/seraph/issues/1008) is **Partial**: goal
discovery planning and public source extraction run only through the composed
Cordis research service, goal-plan provider, guardian consumer and
HTML/text/RSS/Atom format providers, with Python-side plan validation,
pinned provider/config digests (`stale_output` on mismatch), visible blocks
for missing providers and no Python fallback. Discovery now requires the Cordis
host: the managed local run builds the reviewed package with the configured or
PATH Node once its locked dependencies are installed (it never installs them),
and otherwise reports the block with its exact fix in runtime status and the
discovery panel; sources up to 256 KiB cross in bounded chunks; the backend
image builds the package in a pinned Node stage (not yet built in CI or here). CI builds the package for its real-child acceptance and discovery
verticals. See the
[guide section](./12-current-app-guide.md#cordis-guardian-research-1008).

For a shorter reader-facing overview of the current app, start with
[Current App Guide](./12-current-app-guide.md). This status page remains the
dense shipped-state record.

**Bounded general documents: Partial.**
The following correction describes intended post-merge behavior on an open
implementation branch; installed availability requires its independently reviewed
merge. Invoice comparison process identity uses its fixed native publication owner
after actual supervisor readiness and before private source delivery. Current
owner/Root/Goal/task/attempt/input, original durable lease/fence/deadline and exact
capacity are rechecked before bounded history adoption; generic document process
checkpoint writes remain denied. Unknown cleanup retains capacity. This baseline
correction adds no provider, managed TCP, browser or native macOS availability claim.
Availability follows the independently reviewed installed revision containing
the [ADR-031](./decisions/031-bounded-general-documents.md) milestone. The separate
owner-selected local PDF/DOCX/XLSX/CSV read profile preserves invoice comparison,
returns exact citations and immutable original digests, and retains encrypted
private source/evidence readback. Bounded isolated parsing and a local
acknowledged preparation through a persisted reviewed Work
task share the current owners. The static one-step native adapter uses zero
inference, produces a verified reference-only artifact, and exposes at most 16
selected leaf citations in a complete authenticated private view capped at 16 KiB.
Reload uses explicit private readback from the existing task card; late authority
or fence changes cannot adopt a successful preparation. These local mechanics
remain Partial: general question answering and model synthesis are outside this
local-only profile.
Selected-file cockpit intake, bounded isolated
parsing, unsupported reasons and positive original-reader cleanup share current
canonical ownership and quota. Local extraction does not authorize model egress
or learning. A bounded per-start local cross-process lock proof gates new general
uploads on the actual filesystem; missing/stale proof blocks admission without
requiring a new invoice lifecycle service. Interrupted uploads reconcile only
their exact positively closed private lease, never partial-byte adoption or
clock-based release. Known prelaunch filesystem failure cannot retain a parser
slot; late Root/Goal changes or cancellation permit positive cleanup only and
do not adopt evidence. Unknown private output absence stays charged and visible.
Ordinary and array-anchor formula expressions remain inert literals;
data-table formulas and objects without literal expression text are unsupported.
OCR, protected/macro/external-linked sources and general question
answering are outside this profile; Linux mechanics do not establish native
macOS execution or model quality.
Document reading, comparison and building run their parsers only under a hard
memory limit (`RLIMIT_AS`). macOS cannot set that limit, so on macOS these
profiles refuse before any private input with the typed reason
`document_memory_limit_unsupported` and the plain text "Seraph can't read
documents on this computer. It needs a memory limit that this operating system
can't set. This works on Linux." There is no unbounded fallback. Their success
tests are Linux-only and macOS tests assert this refusal
([#1350](https://github.com/seraph-quest/seraph/issues/1350),
[#1391](https://github.com/seraph-quest/seraph/issues/1391)).

**Document generation #1011: Partial.**
The explicit operator-authored generation implementation from
[ADR-031](./decisions/031-bounded-general-documents.md#explicit-operator-authored-generation)
is present in `backend/src/work_board/document_build_*.py` and exposed by
`backend/src/api/documents.py` (`/api/documents/builds*`, source citations and
selection routes): `DocumentBuildSpec` accepts finite `report`, `brief`, and
`table_workbook` specifications, runs signed private review and the original
C1 native `document_build` ToolStep, and emits editable DOCX/XLSX and direct
PDF outputs with a `document-build-output.v1` provenance manifest (`spec_digest`,
`selection_digest`, `task_id`, `attempt_id`, `job_id`, `fence`,
`profile_digest`, and output metadata). The generation family reserves its own
24 MiB, preserves source32/pair16 MiB charges, shares durable process
exclusion/queued priority with comparison, and retains output quota until
explicit positively verified retirement. It separates successful/degraded output
retirement from protected fully-cancelled outputless retirement: blocked Task,
ended cancelled Attempt, cancelled parent and complete settled original
child/effect/cost set. Zero launch still requires the same full stop before
Goal deletion/cutoff; later current authenticated cleanup only reduces
capacity. Actual original stdin/EOF/supervisor wait issues the private
persisted supervision proof; a parser witness alone or missing outer receipt
after restart holds Unknown and charge. Capacity release never settles Task,
effect or cost state.

Source-private pending reservation and physical output readback precede final
native writer adoption; its exact identity-sealed proof and current CAS are
required without full output-file reads in that writer. Later output/download
and retirement still perform physical validation because same-user post-read
replacement remains a local race. Fixed cleanup tombstones before exact
unlink/fsync/final CAS; partial or foreign inventory holds charge. Metadata
headroom preserves the 24 MiB reservation within 8,192 bytes (1,781-byte fixed
private supervision codec). A fresh bounded 4 KiB cleanup-witness read inside
its writer still has filesystem-stall risk. The shared 4,096-row historical
inventory ceiling fails closed; the sequential journey reaching a 4,097th
historical row remains unexecuted and no eviction/recovery bypass is claimed.
Partial because execution is Linux-only (`RLIMIT_AS` enforced; macOS refuses
with `document_memory_limit_unsupported`), and model composition and automatic
iterative repair remain outside this local-only profile. The bounded `.pptx`
slides deliverable (`DocumentBuildSpec.kind='slides'`) shipped separately in
`#1320` / PR `#1800` (`2b2d5363`).

## Task conversation continuity

**Shipped** within the bounded
[#1021](https://github.com/seraph-quest/seraph/issues/1021) milestone contract;
availability requires installation of the reviewed milestone merge:
same-task continuation into a new owned chat, bounded current task intent and
factual references, selected read-only historical recovery, locally readable
authenticated operator corrections with opaque ID/time-only assistant handoff,
separate next actions/questions
and Unknown state. Existing chat paths consume the same bounded current-owner
factual/reference handoff; selected recovered history stays blocked for assistant
egress. Guardian transcript context requires the live current chat principal and
model grant; unscoped service/report callers receive no transcript context.
Worker/review notes are not operator corrections; correction body hashes stay
local. No task ownership, execution authority or model egress is renewed.
The [operator contract](./12-current-app-guide.md#task-conversation-continuity)
names the isolated authenticated SQLite/local artifact and mocked UI checks.

## Typed general-task contract

**Shipped** on `develop` revisions containing the independently reviewed
[#997](https://github.com/seraph-quest/seraph/issues/997) implementation merge: an
ordinary intent-to-reviewed-plan path in the existing Work panel and API.
Before that merge, this describes the intended post-merge source scope. The
[owning operator guide](./12-current-app-guide.md#typed-general-tasks-997)
describes exact revision acceptance, editable invalid proposals, visible blocked
reasons, current typed capabilities and owner-scoped idempotency.

One `WorkBoardTask` and existing `WorkflowRunState` remain the canonical task
and execution owners. Planning uses the governed interactive text consumer
`general_task_planner`, explicit egress acknowledgment and call limits (no dollar
allowance since #1284, [ADR-037](./decisions/037-no-local-cost-limits.md); a
create request's `max_cost_microusd` is accepted and ignored); execution
retains current tool permissions, approvals, descriptor revisions, durable
effects and private artifact readback. Output contracts are checked before
effects; mediated approval waits require explicit exact continuation of the
same attempt and original deadline, with generic resume blocked.
The approval wait commits its exact binding, no-contact proof and task/Root
pause together; a fast approval preserves the same continuation. MCP task
response bytes and parsed output are bounded before result adoption; oversized
contacted responses retain visible unresolved liability.
Oversized outgoing POSTs fail before contact while a task guard is active on
that connection, including oversized concurrent interactive POSTs whose binding
cannot be decoded within the bound. Bounded calls and other connections remain usable.
Provider-free isolated integration receipts prove the current native file-read journey,
mediated MCP approval continuation and replay boundaries, not
model quality or improved outcomes. Tasks explicitly record no learning.
**Bounded native interpreter (#998): intended Shipped scope after reviewed
merge.** Availability requires the installed `develop` revision containing the
independently reviewed [#998](https://github.com/seraph-quest/seraph/issues/998)
implementation merge. Its [operator contract](./12-current-app-guide.md#bounded-native-task-interpreter-998)
extends accepted plans into actual native tool children, dependency readback and
private final artifacts under the same Root, Goal, original attempt, deadline
and accepted inference group. Bounded acknowledged continuation shares the
original call limits; manual zero-call plans make no model contact.
Safe pause and same-attempt resume preserve original authority. Paused edits
replace the full Plan while freezing admitted, started and completed rows,
without granting a lease or renewing execution. MCP typed discovery binds the
stock client's exact advertised input schema and bounded output contract to
current policy and connection identity.

Cancellation fences late adoption immediately, but unresolved original callbacks
remain `pending`; actual closure with uncertain effects becomes
`callback_closed_outcome_debt`. Only positive closure without debt establishes
`fully_cancelled`. After the original Future physically returned and output was
verified, cleanup can settle debt from the same source-retained original root,
exact original intent, canonical call and artifact readbacks, and literal private
output bytes, without parent output adoption or new execution. Workspace settings
may have moved; that read still requires the original source witness and root
identity. Missing, foreign or tampered evidence, a changed original-root inode,
or uncertain callback closure retains debt and cannot authorize replay.
Fixed protected-history capacity is reserved before contact;
capacity exhaustion rejects admission early. Isolated Linux API/file/stock-MCP
and UI receipts cover private physical readback, approval of the same child,
restart boundaries, full-capacity cancellation and `no_learning`; macOS execution
and live external/provider usefulness remain unverified. The current Python
managed lifecycle remains the execution owner before the separately owned
[#1007](https://github.com/seraph-quest/seraph/issues/1007) bridge migration.
**Bounded specialist delegation (#999): intended Shipped scope after reviewed
merge.** Availability requires the installed `develop` revision containing the
independently reviewed [#999](https://github.com/seraph-quest/seraph/issues/999)
implementation merge. Its [operator contract](./12-current-app-guide.md#bounded-specialist-delegation-999)
extends an accepted native task with actual specialist Work cards, private
copied handoffs, durable wait and physically verified child outputs. The original
group admits at most two active and four retained specialist children, depth
one, and shares its twelve-call ceiling and original deadline (delegation sums
steps and calls; no dollar allowance since #1284). Parent/child navigation is informational; reserved identities do not
mean that a child has been claimed or executed. Completion remains no-learning.

An authenticated private child reservation preserves and revalidates the
parent's original immutable reviewed-method authority while executing only its
narrower reserved plan. Ordinary public admission still selects the current
method and enforces its complete sequence. Lesson projection matches each
callback to its verified admitted continuation revision and unchanged frozen
step; method acceptance rechecks compatibility against the actual started
registry when available. Descriptor projection grants no authority. The genuine
reviewed-method journey completes the original source and operator review, then
brings both next-task children to Done and their parent to Review, awaiting its
separate operator completion.

The four proposal and specialist accounting readers use private indexed
owner/classification checks and at most thirteen group rows, preserving all original liabilities and
detecting overflow beyond twelve. Startup strictly classifies legacy rows in
batches of at most 128. Historical financial seals retain their original typed
defaults and field presence without resealing. The private hint grants no
authority and is not a direct-database-tamper integrity seal. Stopped stdlib
workspace backup/restore accepts the sole added hint column; restored NULL hints
require canonical startup migration before accounting readiness. Since #1086
the hot accounting writers and status reads no longer load the deployment
ledger: they verify the witness, the root of stored row digests and the rows
they touch, and admit against digest-sealed running totals; full verification
(every row) runs in the background. Since #1095 the rare writers
and readers (recovery, settings saves, denial quiescence, research funding,
cancel and readback) use the same bounded verification, and every full pass
(at startup, after 256 ledger writes and every 10 minutes) runs on a worker
thread without the writer lock; only a failed pass or a writer's own failed
bounded check reads the whole ledger under the lock, and reseals.

Private handoff publication derives at most twelve specialist callback identities
from validated original-group reservations and uses exact unique run-identity
lookups with the original owner, Root, reservation and current-delegation gates.
The existing full Vault fingerprint still scales with secret rows and bytes;
the entire publication path is not claimed independent of global workspace size.

Original-root cancel and held pause fence further work while retaining Unknown
callbacks, effects and contacted cost liabilities. A failed sibling does not
discard an already verified output. The current authenticated owner can inspect
eligible physical child outputs and explicitly accept an immutable partial
review, including after the execution cutoff. This preserves the original
Task, Attempt and stop state; it cannot complete the task, settle liabilities
or resume work. Current unresolved job/effect/cost counts remain separate from
the accepted decision's historical debt. Exact action replay requires current
paired-owner authorization; recovered read-only access cannot issue or replay
the decision. Isolated Linux native/API/stock-MCP, accounting and UI receipts
cover copied-evidence boundaries, durable waits, failed-sibling retention,
stop races, physical selection and authenticated restart replay. They establish
neither model quality nor general callback recovery; native macOS execution and
live external/provider usefulness remain unverified.

**Communication preparation (#1016): intended Partial scope after independently
reviewed merge.** This is source-branch behavior until the installed `develop`
revision contains that merge. One accepted original task composes actual native
Mail reply drafts and Calendar meeting preparations from explicitly selected,
currently granted sources under the same original inference group and cutoff.
The private encrypted five-field plan retains exact source provenance and
affected-only blockers. Each selected send or owned-event reschedule uses its
own fresh exact preview, immutable approval, existing native action and
independent provider readback; validating a subset performs no effects.
Unknown contacts retain their original effect records and never trigger
automatic replay. Since #1284 there is no source or communication dollar
allowance; a `max_cost_microusd` in a create request is accepted and ignored. Read-only RecoveryGoal observation cannot renew an old write.
Recovered selection grants no private-body access; generic Calendar readers
remain root-only. Stored configuration alone establishes no readiness.

Deliberate exact-task cleanup reports verified aggregate absence or unresolved
cleanup. Access expiry does not delete bytes, and aggregate cleanup leaves
original Mail drafts, plaintext Calendar briefs and approval/effect history with
their existing owners. Isolated authenticated native/API and UI receipts prove
these bounded mechanics and explicit `no_learning`, not live-provider usefulness,
model quality or native macOS execution. Unresolved native process exits 139/245
remain a validation limitation; a single debugger run passing 24 tests does not
erase those failures or establish runtime readiness. Only positive cleanup has
captured authenticated API wire evidence; unresolved cleanup has service/UI
coverage. See the [operator contract](./12-current-app-guide.md#communication-preparation-1016).

**Task lesson drafts (#1000): intended Shipped scope after merge — supported
proposal-only lessons.** This capability provides private,
owner/source-bound inert `TaskMethod.v1` drafts from recorded ordinary native
tool steps or the exact registered formatter contract and explicit corrections,
truthful failed-task provenance (including the host-blocked actual formatter),
authoritative source discovery and separately opted-in automatic proposals
limited to two durable starts per owner/UTC day. Unsupported corrections produce explicit
no-change. Automatic outcomes have content-free task receipts; exact replay
repairs a missing evolution receipt off-loop without duplicate proposals.
Policy mutations require an exact revision. A degraded or oversized advisory
evolution mirror preserves existing bytes and does not hide the canonical draft.
Automatic completion avoids evolution-file writes, retains one off-loop private
staging worker until positive completion, and exposes exact-attempt timeout and
restart recovery outcomes without allowing a cancelled callback to progress
into proposal commit. Native process witnesses support Linux and the fixed
macOS ABI; unknown restart proof visibly retains capacity while same-process
workers and manual review remain usable. macOS native execution is unverified
on the Linux validation host. It makes no
inference call, grants no trace-egress permission and
does not infer a positive preference from success. The named #1000 proof is an actual
authenticated failed formatter journey with terminal failure, proven process
cleanup, private inspectable candidate and no output adoption, plus isolated
M5/evolution/dispatcher regressions. Successful formatter execution is not
claimed: this host denies bubblewrap loopback setup. See the
[operator contract](./12-current-app-guide.md#task-lesson-drafts-proposal-only).

**Reusable general procedures (#1002): Shipped in `develop` through #1053.**
The independently reviewed milestone adds source inspection, server-offered ordinary scalar parameter naming,
immutable inert saving and separate signed M5 review in the existing Task
Inspector. The exact seven-field `ProcedurePlan.v3` preserves every original
registered typed step, fixed input, symbolic dependency, output contract and
producer/version pin. Unsupported or forbidden leaves block the whole save;
legacy receipts without original producer pins require a fresh eligible source
(`source_contract_review_required`) while ordinary legacy continuation remains
unchanged. This extends the current Python lifecycle; it does not introduce a
Cordis bridge, authored executable pack, tool registry, queue or authority owner.

The exact current signed method/version/digest/pointer revision can construct a
new triage Task with strict fresh inputs. Explicit promotion uses existing
durable native execution, fresh jobs/Attempts/deadlines/call limits and current
effect approvals. Full independent plan comparison and same-writer pin/body/
original-event checks fence publication and exact-key replay; a changed method
or body cannot create another Task under the original key. Family disable selects
signed baseline, activation requires exact reviewed prior selection, rollback
restores only the exact eligible previous signed pointer, and explicit canonical
deletion writes a tombstone and hides candidate content. Existing admitted pins
retain their identity under current authority/source/expiry and tombstone checks.
Generic recall/indexing remains excluded; each exact scope retains the
16-version bound. Typed artifacts have a 64KiB bound and full Vault/secret checks,
without changing the 2,000-scalar generic M5 prose limit.

Named provider-free Linux receipts cover the actual mixed research/file/
registered-MCP source, save/adopt, fresh invocation with changed ordinary values,
distinct native approvals and literal physical readback, same-key A-to-B denial,
exact prior rollback, restart and disable/activate/tombstone readback. The
focused source/producer/native run passed 36 checks, the consumer regression run
66 and the UI run 64; these separate proof runs retain their own source epochs.
Scripted final service transports and actual local SQLite/private-file effects
prove mechanics, not provider quality, learned improvement, general usefulness
or native macOS execution. Whole cumulative independent review passed before
the milestone merged through #1053. See the
[operator flow](./12-current-app-guide.md#reusable-general-procedures-1002)
and [accepted contract](./decisions/028-reviewed-task-methods.md).

**Reviewed task methods (#1001): Shipped on `develop` revisions containing the
independently reviewed milestone merge.** Earlier revisions require that merge;
branch-local receipts do not establish availability. Explicit review accepts
immutable closed `TaskMethod.v1` or `ResearchStrategy.v1` data into signed
canonical M5 patterns and an atomic signed Goal-revision/family selection, with
at most 16 accepted versions per scope. Generic recall and M5 selection exclude
these methods. New general tasks apply supported registered tool sequences and
finite guards through existing PlanSpec/native execution; public discovery
applies approved research fields within its original finite programme grant.
Structured research proposals require exact completed research-dossier sources
and verified native output. The existing Inspector exposes bounded structured
research fields only for that verified source, shows original Task/Attempt/Goal
revision/references/observed receipts in private and canonical inspection, and
requires explicit acknowledgment before adoption. Candidate preparation remains
inert; known-candidate recovery reads the same draft and uncertain preparation
requires explicit same-request reconciliation. Dossier execution itself remains
explicit baseline.
Unsupported formatter capability steps cannot activate a general-task method.
Rollback selects baseline for future work while an admitted original immutable
pin may continue under current source and authority; tombstones and revocation
still deny it. Missing, invalid, changed or revoked state blocks rather than
silently downgrading; only demonstrably never-selected scopes preserve ordinary
baseline. Selected recovered logins are read-only.

Named provider-free Linux proofs exercise an authenticated completed native
general task, operator completion, exact source discovery, review and subsequent
native physical output with the selected method; a completed research dossier,
structured proposal, signed adoption and subsequent real public discovery; and
rollback, original-pin continuation, explicit future baseline, recovery,
signature/source/selection tamper and pre-contact revocation. Independent review
is required for the milestone merge. These receipts establish bounded mechanics,
not learned quality, live-provider usefulness or native macOS execution. See the
[operator contract](./12-current-app-guide.md#reviewed-task-methods).

**Finite public goal programme authority: Shipped** on `develop` revisions
containing the independently reviewed
[#1003](https://github.com/seraph-quest/seraph/issues/1003) implementation merge.
This is the intended post-merge scope; before that merge, it describes only the
source branch. Supported controls include operator-supplied public-brief review,
finite stable-owner authority, pause/revoke and passive correction/expiry
recovery under [ADR-027](./decisions/027-standing-public-goal-programmes.md).
Discovery and digest execution are not supplied by this authority milestone.
Canonical Goal storage and native job/artifact/accounting responsibilities remain
with their existing owners. The isolated Linux SQLite/ASGI receipt covers
configuration/control, original finite logout/restart clocks, strict review,
owner recovery, native-writer binding validation and fail-closed corrections;
external sockets and inference are denied, with zero reservation/spend.
Executor contact/adoption CAS integration is still required before executor
activation. macOS execution, provider availability and model usefulness are not
established by these mechanical checks. Since #1284
([ADR-037](./decisions/037-no-local-cost-limits.md)) programmes have no inference
dollar allowance and new programmes store none; `programme_zero_budget` and
`programme_allowance_exhausted` are no longer produced. A one-time startup step
pauses every programme that is not ended and whose stored
`max_inference_microusd` is exactly 0 (`programme_paused_no_allowance`, note
"Paused: it had no inference allowance. Resume it to run."), keyed on the
stored value, not a date; a programme with a positive stored allowance keeps
running without a limit.

**Finite public Goal discovery: Partial.** The current Python executor for
[#1004](https://github.com/seraph-quest/seraph/issues/1004) extends the existing
programme, native job/artifact/accounting and scheduler owners. Its bounded
operator journey includes fixed search, exact manifest selection, cited local
brief/readback, first findings and later quiet outcomes, inert checklist proposals
and explicit `no_learning`. Original deadlines and occurrence, query, source and
inference-request counts remain binding across days; generation spend is
recorded for display only (no programme allowance since #1284).
Accepted narrower limits and exact whole-output stage references are enforced;
manifest derivation binds original physical HTTP response readbacks separately
from artifact digests. Finite search-block causes survive authenticated history
recovery without query/HTML exposure or provider replay. Untouched invalid queued work can
close only through the existing canonical deny-only cancellation writer; claimed
or uncertain effects and any cost-bearing work remain held. Only a request still
in flight (reserved or contacted) holds the next occurrence: a finished
occurrence whose requests the provider has not priced yet holds nothing, and a lost
outcome stays held by its run status and effect ledger, never replayed (#1295).
Explicit operator inspection/readback is available in the Goal panel. See the
[operator contract](./12-current-app-guide.md#finite-public-goal-programmes).
Isolated Auth/SQLite, owned local HTTP and scripted inference receipts establish
mechanical contracts and failure boundaries. Whole cumulative independent review
and merge are still required; real provider/model quality, native macOS execution
and digest delivery were not established by the #1004 receipts; #1005's bounded
delivery mechanics have their separate receipts below.

**Daily programme digest and follow-through: on `develop` revisions containing
the #1005 milestone merge, Shipped.** The validated feature-branch implementation
awaits independent review and merge on earlier revisions.
The [#1005](https://github.com/seraph-quest/seraph/issues/1005) slice implements
the current Python scheduler's local 08:00 stable-owner/day Inbox receipt,
bounded same-receipt pending/finalization, passive blocked recovery, persistent
finding defer/dismiss and a same-card inert C1 task proposal. Existing native
task acceptance/execution and verified physical checklist readback link completed
output to the original finding. Original Goal/generation/Root/source freshness
and canonical publication fences remain binding; recovered Goal reads grant no
task creation authority. This adds no model calls or alternative execution/cost
owners and leaves discovery's UTC occurrence and original clocks unchanged.
Optional native delivery uses the existing outbox, recipient-bound opt-in,
owner-wide one-digest/one-cited-deadline slots and canonical quiet/claim fences;
ambiguous display consumes the slot without automatic retry. Home distinguishes
actual run/source/output evidence from the next digest timer and source
eligibility under the existing UTC cadence, scheduler and native holds. Unavailable or blocked eligibility has an explicit reason; it
does not promise execution. Source freshness is rechecked in the final C1
publication writer, so expiry after staging cannot publish a Task or bind its
proposal artifact. Existing private unbound staging retains its size bound/expiry
cleanup. Missing, unreadable or altered physical sources finalize the original
pending receipt with passive blocked recovery and bounded digest/status reads;
cited source reads require review. An opted-in deadline failure retains a bounded
negative memo without repeated unchanged-tick file reads, a notice slot or task
creation. Actual source-file unlink, tamper and truncation journeys verify these
failure paths. See the
[operator contract](./12-current-app-guide.md#daily-programme-digest-and-follow-through).
Focused isolated Linux SQLite/concurrency checks and a literal HTTP/native C1
file journey and two-programme cited-deadline/native-slot readbacks prove these
mechanics with inference intercepted at its owned transport. Provider/model
quality, actual external spending and macOS native display are not
established by these receipts.

## Bounded operator workflows (program #899)

The [#899 program](https://github.com/seraph-quest/seraph/issues/899) joins
existing goals, tasks, native jobs, approvals, artifacts and canonical memory
into complete bounded operator journeys. Availability depends on the installed
`develop` revision containing the final independently reviewed program merge.
Before that merge, integration-branch receipts establish only their named
implementation boundaries; configuration alone does not establish Shipped
availability. The implemented profiles retain the runtime and proof limits below
after merge.
The [Current App Guide](./12-current-app-guide.md) describes the operator flow;
the Constitution and ADRs remain the target authority.

| Operator outcome | Declared behavior and boundary |
| --- | --- |
| Return to work and recover interruptions | Stable ownership, separately reviewed continuity recovery, a guided first verified result and task attention controls preserve inspectable history. A fresh login does not restore expired execution grants or unknown-effect authority. |
| Run bounded plans and research | Durable inference request records, priorities, reviewed artifact dependencies and finite read-only research children retain owner, deadline, call-count and recovery state. Verified child outputs gate parent adoption; an uncertain effect is held for reconciliation instead of triggering blind replay. Since #1284 no dollar allowance applies; since #1295 a finished request NEAR has not priced yet does not block research recovery, including after a restart, and does not make cancellation uncertain when its child succeeded; one whose child did not succeed still makes that child `unknown_external_effect` on cancellation. |
| Review practical execution | Tested repository publication, finite Python/Node repair profiles, exact-site private reading and literal PDF/CSV comparison produce reviewable native receipts and readback. Host-user execution is not OS isolation; optional Linux sandbox enforcement has its own readiness gate. |
| Use evidence in the next decision | Source-bound working sets, evidence-conflict invalidation and explicit procedure recommendations recheck current provenance. Learning requires separate review; success alone does not authorize memory change or demonstrate improved decision quality. |
| Understand and revoke capability authority | Effective grants and coordinated revocation expose current permission. Reviewed local and authored packages bind exact versions, digests, schemas and execution profiles; unavailable isolation, quarantine or changed authority blocks new dispatch. Installation alone is not executable trust. |
| Supervise connected actions and attach context | Paired Telegram controls, one exact Gmail reply, one owned nonrecurring timed Calendar reschedule without attendees, the fixed Forgejo title transaction and deliberate ordinary Chromium text selection require their own finite permissions and approvals. Private outputs use current-owner reads and explicit cleanup; they do not become generic model inputs. |

Readiness remains specific to the selected profile. The CPU core, canonical
workspace and operator controls work without a local model, GPU, VLM service or
optional companion. [ADR-040](./decisions/040-operator-own-model-server.md)
accepts the operator's own OpenAI-compatible server as a per-slot choice. The
text, vision and embedding slots on the operator's own server are **Partial**
(PR 2 backend, PR 3 Settings → Model controls, PR 4 vision and embeddings):
the operator can check the server, pick a listed model, consent under the
honest label, save each slot and run Test from Settings → Model; text routes,
the Work verticals and repository repair, screenshot analysis and memory
embeddings dispatch to it. OpenRouter is retired by policy (ADR-035, #1147 PR3a): no
route makes new OpenRouter contact. Text routes (report, memory and agent
reasoning synthesis, streaming chat, chat-agent tool turns and Cordis
`inference.request`) resolve to the NEAR TEE text slot when the operator
configures it (#1147 PR3b/PR3c, **Partial**); screenshot vision resolves to the
NEAR TEE vision slot (#1147 PR4, **Partial**); every other route (embeddings),
and every route without a ready slot, reports blocked
(`no_active_provider` or the slot's reason). Work verticals move to the NEAR
TEE text slot through one shared vertical helper (#1159, **Partial**): each
keeps its durable job, reservation and adoption contract, runs every NEAR TEE
precontact gate (sealed denials, catalog receipt, proofs, `x-no-aliasing`),
and settles from NEAR billing inside its broker lease, with no fallback. On
NEAR TEE now: general-task and specialist planning, Work Board card
proposals, guardian opportunity assessment and plan generation, research
dossiers (child synthesis and programme discovery requests), Mail reply
drafts, Calendar meeting prep, communication preparation and, since #1184,
repository repair (`repo_repair_source`, **Partial**): its iteration consents
to the exact NEAR TEE body (`finalize_iteration_egress` builds the body the
text slot sends), its route digest names the NEAR target (fixed base, slot
profile and contract hash, model, `x-no-aliasing`), its code-egress consent
names `near_tee` and says the NEAR gateway receives the source and
diagnostics as plaintext. While the call runs, a model-fabric egress binding
lets the NEAR TEE adapter send only that exact request: any other body or
target is refused in `prepare_near_tee_call`, before any reservation, and
again at the precontact guard. The single-shot repair consent pins the same
exact body and route digests, and its preview shows the model and the plaintext
disclosure before the operator allows it (#1195). A repository-sized slot at real NEAR prices
costs about 2.7k micro-USD per request; that is spend history only, since
ADR-037 (#1284) removed the slot bound and the Task/Goal cost limits. Every other per-request gate
(model echo, `x-no-aliasing`, billing readback) is unchanged; `near_tee_route_unsupported` is no longer produced and stays only
as a label for Tasks already blocked with it. A NEAR TEE answer that is not adopted (for
example `near_tee_output_truncated` for a JSON draft cut at the slot's output
bound) settles its NEAR cost and blocks the Mail or Calendar card with that
code. Every vertical blocks
before any job, reservation or contact with the same precedence as Settings'
`inference_block_reason`: `provider_policy_revoked`, then the NEAR TEE slot's
own reason (for example `near_tee_credential_required`), then
`openrouter_retired` (retained OpenRouter configuration) or
`no_active_provider`; the Work Board explains each code. A guardian plan
route denial before admission blocks with its stable reason instead of
`outcome_unknown`. Guardian opportunity candidates stay queued with that
reason, without a durable job, until a NEAR TEE route exists (they then
resume) or their deadline closes them. The optional NEAR text Work
capability (ADR-025) is unchanged apart from the shared NEAR client. Linux optional isolation proof does not
establish macOS execution: macOS remains a peer core-host target with unexecuted
native/companion boundaries named by each adapter. No paid model, real Google
account or Mac host is a prerequisite for local implementation acceptance.

External-effect recovery preserves the original deadline, fence and liability.
Gmail and Calendar read-only observations are separate outcomes alongside an
original Unknown receipt; they never resend or silently declare the original
write successful. Private-content availability is checked independently from
historical success. Cleanup uncertainty remains visible and charged where the
selected profile requires positive physical settlement.

The [Forgejo title profile](https://github.com/seraph-quest/seraph/issues/925)
uses a local pinned-service proof profile; production Codeberg remains blocked pending
separate account/site/version acceptance. Local revoke invalidates Seraph's
authority and credentials; it does not prove provider logout or undo history or
notifications. The [exact Forgejo issue and comment forms](https://github.com/seraph-quest/seraph/issues/1013)
(`forgejo.issue-create.v1`, `forgejo.issue-comment.v1`) are **Partial**: under
[ADR-029](./decisions/029-profiled-browser-interactions.md) a reviewed form is
prepared with scripts disabled, exact-approved once, submitted by one native POST
and read back through the numeric API; site, account, profile or value drift
invalidates the approval, and a lost response stays Unknown with no replay.
Local acceptance uses a disposable signed Forgejo 15.0.9 and Chromium with its
own sandbox; production Codeberg stays blocked. The paused native POST carries no
`Sec-Fetch-Site`, so Forgejo's cross-origin check is not an independent control;
backend-only cookies and the exact validated single POST are. Requiring a genuine
`Sec-Fetch-Site` at handoff is a follow-up. The [selected-text companion](https://github.com/seraph-quest/seraph/issues/926)
permits ordinary top-frame Chromium text with local preview and deletion-only
redaction, exact Task/Goal approval and encrypted D1 attachment. It excludes
screenshots, clipboard and background capture, records no learning or analysis,
and cannot guarantee that an ordinary webpage contains no sensitive text.

These mechanical receipts do not measure live model quality, production
reliability, comparative advantage or universal security. Independent program
review and the combined documentation build gate promotion to `develop`;
milestone review and PR state belong to GitHub, not this inventory.

## Optional NEAR HTTPS text inference

The narrow [#959](https://github.com/seraph-quest/seraph/issues/959) native text
capability under [ADR-025](./decisions/025-near-https-text-inference.md) is
**Shipped** on `develop`, disabled by default. Its named keyless managed UI/runtime
and intercepted native/accounting/readback receipts cover local mechanics;
they do not establish live provider availability, billing or model quality.

The declared operator path is one private text question through the fixed
`near.text` HTTPS route and `z-ai/glm-5.3-flash` model. The adapter uses ordinary
HTTPS certificate validation; NEAR receives plaintext. The keyless/intercepted
receipts do not prove a live provider TLS handshake. No verified TEE or
end-to-end encryption claim applies. Local `configured` status means current
credential, consent and accounting readiness, never provider availability.
NEAR uses the existing shared deployment ledger and serial inference broker;
global egress revocation covers both NEAR and OpenRouter. Missing or invalid
billing never replays inference. Since #1284
([ADR-037](./decisions/037-no-local-cost-limits.md)) it records the request as
"not priced yet" and no longer ends the job in `cost_liability`; a job already
in that status keeps its reconcile control, and settling is optional and only
records a charge. Private output requires current authority. The task
requires human Review; successful execution supplies no automatic approval.
Every outcome records `no_learning`.
Since #1147 PR3b (ADR-035) the route uses the shared NEAR client: every NEAR
text request, inference and billing readback, also sends
`x-no-aliasing: true`; the response model echo check is unchanged. The ADR-035
catalog-receipt gate for `near.text` is not implemented yet.

## Text, vision and embedding slots on the operator's own server (ADR-040, #1452 PR 2 to PR 4)

**Partial** until live operator use. PR 3 adds the Settings → Model
controls ("Where models run": NEAR AI or Your own server per slot, text only;
address, write-only key with fingerprint readback, Check server, model picker
that lists parked models, limits with the 600 s timeout note, explicit
consent under the backend's honest label, Test, plain blocked messages) and
own-server states in the Model card, covered by mocked-fetch component tests
(`frontend/src/components/settings/OwnServerPanel.test.tsx`,
`ModelCard.test.tsx`, `frontend/src/lib/modelFabric.ownServer.test.ts`). The
Model card treats the own-server chat route in `/api/runtime/status`
(`active_provider_policy: "own_server_only"`) as authoritative, as it does
the NEAR route: chat is on only when that route is ready, and a blocked
route shows its plain `reason_label`. Without that route, or from last-known
settings, the card falls back to the slot status and never shows chat as on.
The cockpit chat status shows the same route and plain reason. For NEAR TEE and own-server text slots, the nested model-fabric readiness in that API response also follows the effective chat route (#1484). Disabled by default; an existing settings file reads back unchanged. The
`own_server` provider serves the text slot (non-streaming, streaming and
chat-agent tool turns) when the operator sets the slot's provider to their own
server. `POST /api/settings/model-fabric/own-server/check` resolves the
entered base URL, refuses any address outside loopback, RFC 1918, ULA and the
Tailscale range (and Tailscale's service addresses, link-local and Seraph's own
loopback ports), reads `GET <base>/models` over the pinned client and stores
the endpoint record and model list in `own-server-endpoint.json`; the endpoint
revision changes only when the base URL or the address set changes. The
model-fabric PUT takes `own_server` as its own witnessed mutation (write-only
`vault:own_server_api_key`, fingerprint readback, per-slot provider choice,
explicit acknowledgement); consent is bound to the provider, the endpoint
revision and the model. Every request re-resolves the host and refuses with
`own_server_address_changed` before sending anything when the address set
moved; failures (`own_server_unreachable`, `own_server_timeout`,
`own_server_http_error`, `own_server_redirect_refused`) fail the request with
no fallback to NEAR. Calls run inside the shared broker lease and settle at
zero cost (receipt cost kind `no_charge`, "operator's own server, no
charge"). The model-fabric canary endpoint runs the own-server Test over the
pinned client. The Work verticals (planning, Work Board proposals, Mail,
Calendar, research, guardian opportunities) reach the slot through the shared
vertical helper (journey tests cover planning, proposals, Mail, research and
repository repair; Calendar meeting prep and guardian opportunities share the
helper without an own-server journey test yet); repository repair consents to
the exact own-server body and target and its code-egress consent names the own
server and its host. A check
of an unsaved address never replaces the saved slot's record, and a saved key
is dropped when the scheme, host or port changes without a new key.

PR 4 adds the vision and embedding slots (still **Partial** until live
operator use). The embedding slot is blocked with
`own_server_embedding_test_required` until its Test measures the vector
dimension, kept in `own-server-tests.json` and bound to the endpoint
revision, model and profile hash (it never expires by age). The vector
namespace carries the provider with the endpoint revision
(`own_server:r<n>`), the model, the dimension and the schema version; other
namespaces are never queried and recall is lexical until the current one is
complete. The re-index job follows the slot's provider: operator-started,
checkpointed, resumable, cancellable, at background priority, with a
memory-egress consent that names the destination host and endpoint
revision. Screenshot analysis on the own server uses json_schema only after a
passing structured-output check of the exact profile, else strictly validated
prompt JSON. Every call runs in the shared broker at zero cost; a failure
never falls back to NEAR. Covered by `backend/tests/test_own_server_vision_embedding.py`
against a fake server.

PR 5 retires the env-driven local model path, so the own server is the only
path to an operator-run model. A completion or agent call without a governed
request context is refused before any contact (`no_governed_route`); the
direct LiteLLM and model-wrapper `generate` transports are deleted, and the
dispatch inventory test proves none remains. The `local`/`ollama` provider
kinds, local-gemma profiles, the strict-local gate, the local runtime profile
verifier, the GPU/VLM wrapper runtime and their settings are gone; the old
`LOCAL_*`, `SERAPH_VLM_*` and `LOCAL_VLM_*` variables are ignored, named (never
valued) in a startup notice and in the production preflight's
`ignored_retired_env`. Covered by `backend/tests/test_retired_local_model_path.py`.
The startup notice call and the `app.py` runtime-label cleanup land after the
app-startup move (#1461).

## NEAR TEE text slot (ADR-035, #1147 PR3b/PR3c)

**Partial** until live operator use. The `near_tee` provider adapter serves the
text slot of the model fabric, non-streaming, disabled by default. The operator
picks one canonical model from the closed ADR-035 text allowlist, stores a
separate write-only `vault:near_api_key` (fingerprint readback only), sets
input/output/timeout limits, and grants a revision-bound purpose consent with an
explicit plaintext-to-NEAR acknowledgement. There is no per-request reserve or
spend ceiling ([ADR-037](./decisions/037-no-local-cost-limits.md), #1284):
spending limits are set in the NEAR account. Saves use the witnessed revoke→
ledger→activate publication with revision CAS; global revoke blocks the
slot and no save resurrects revoked consent.

An explicit, authenticated **catalog check** reads only NEAR's
`/v1/model/{id}` record (no inference, no operator content, no credential) and
stores a content-safe receipt bound to the slot's complete profile hash and the
current configuration revision; any later settings save requires a new
check. Since the ADR-035 amendment 2026-11-14 ([#1178](https://github.com/seraph-quest/seraph/issues/1178))
the receipt and the capability checks are a one-time setup gate that never
expires by age: a receipt stays in force while model, profile hash and
revision match, and a NEAR TEE proof while its profile hash and the NEAR
credential match (a new key needs the checks again; `proof_ttl_seconds` is
advisory for these slots). Seraph re-reads NEAR's public catalog in the
background (keyless, no consent, no broker lease) at startup and every
`min(catalog_ttl_hours, 6)` hours; those reads only update "last confirmed"
and raise a non-blocking Settings warning when NEAR reports a disqualifying
change (a failed read keeps the last confirmation); they never block
dispatch, which the model echo and request errors still police. It parses NEAR's catalog record shape
(`metadata.architecture` modalities, `maxOutputLength`; an absent output limit
allows at most 8192 output tokens). Readiness (#1167, ADR-035 amendment
2026-11-14): `isReady: true` passes, an explicit `isReady: false` fails
`near_tee_catalog_not_ready`, and an **absent** (or JSON `null`) `isReady`
passes only on an
otherwise eligible record (`vllm`, attestation supported, verifiable); the
receipt records `is_ready: null` and `readiness_basis: absent_flag_attested`
and Settings says readiness was inferred (this is how
`deepseek-ai/DeepSeek-V4.1-Flash-1017` passes). Dispatch re-validates the receipt locally and never
refreshes it; a missing, failed or rebound receipt blocks the slot (age
never does). Dispatch also needs current capability-check proofs (operator-triggered
mechanics only, through the broker and ledger). Structured
callers (`general_task_planner`, `strategist_agent` and the external-content
routes that left it in #1111, `session_consolidation`)
need a current `structured_output` proof whatever NEAR's catalog lists; the
catalog's `structured_outputs` feature is recorded as a fact, not a
capability, and Settings shows the text slot's structured-output state
(`structured_output_capability`) with a **Run structured output check**
button. Capability checks send 64 output tokens, or up to 1024 (never above the
slot's maximum output) when the receipt lists `reasoning`, because reasoning
tokens count against `max_tokens`. An answer ended by the output bound with no
content, or a JSON (`response_format`, vision) answer ended by it, fails as
`near_tee_output_truncated` after its cost settles. For reasoning models
Settings recommends a maximum output of at least 4096 (guidance only).

Text routes (`completion_with_fallback`, guardian/report synthesis such as
`end_of_day_goal_report`, `screenshot_observation_digest`, `daily_briefing`)
reach the NEAR transport through the one shared broker, with chat priority,
the serial bound of one and one durable request record per call. Requests carry
the canonical id with `x-no-aliasing: true`; a different response model fails
the call after its cost is recorded; reasoning fields are never answer text.
NEAR `/v1/billing/costs` readback runs inside the lease, best effort within the
time left before the deadline. A charge of any size is recorded as spend and
the answer is delivered; a missing charge records the request as "not priced
yet". Either way the lane is released when the provider callback has finished
and the next request is admitted (ADR-037). Checks that must hold when bytes
would leave (the `x-no-aliasing` header, current policy, and at least one
second left before the deadline) run under the contact writer: a lease granted too late is a durable never-contacted
denial, not an Unknown.
Streaming chat and tools (#1147 PR3c, **Partial**): streaming text routes
(WebSocket direct chat, Cordis `inference.request` interactive and background
purposes) stream through the same broker lease. Server-sent events are read
with byte and line caps, identity encoding, no redirects and strict JSON; the
model echo is checked on the first chunk carrying `model` (a mismatch stops the
stream); reasoning deltas are never emitted. Billing is read back after the
stream in the same lease, best effort within the time left; deltas already
delivered are never retracted, and a failure (echo mismatch, deadline cut,
protocol error) records its cost and fails the turn. A
caller that stops reading or is cancelled once NEAR has answered (closed
stream, WebSocket timeout, Cordis output cap) closes the provider stream, still
reads billing back and settles with `near_tee_stream_cancelled`; the lane is
released (tested). A missing cost is recorded as "not priced yet" and does not
hold the lane. Lightweight REST/WebSocket chat turns on the slot set their inference
deadline 2s inside the 60s (or lower) outer turn timeout, so the stream and
its billing finish before the outer cut; `/api/runtime/status` reports this as
`chat_turn_cap`, and a slot timeout above the turn deadline is reported and
refused. Chat-agent
tool turns send OpenAI-compatible `tools` with the existing forced
`tool_choice: "required"`, non-streaming; only a model whose catalog receipt
lists `tools` may serve them (`near_tee_model_tools_unsupported` otherwise),
tool arguments are parsed as strict JSON objects (duplicate keys and invalid
JSON rejected) and calls to tools that were not offered fail closed. Streaming
and tool turns each need their own fresh `streaming` / `tool_use` capability
check. `/api/runtime/status` `chat_agent` reports the NEAR TEE route, model and
dated catalog label when the slot is the active provider, otherwise the slot's
blocked reason with no provider. Its top-level `provider`/`model` (and the
operator posture's runtime) name that same serving slot, or `none` / "not
configured" when no slot serves chat; the environment default model appears
only as `default_model` (#1189). Chat-turn result adoption authenticates the
operator root session captured at admission behind a conversation-scoped chat
principal (a revoked root or a different owner is not adopted; the cost still
settles). Cordis requests above the slot's output limit are refused with
`inference_max_tokens_exceeds_route`. PR3c adds `streaming` and `tool_use` to
the slot profile, which changes its hash: after upgrading, re-run the catalog
check and every capability check. Vision is the separate slot below
(PR4); embeddings: see below.
Labels say "TEE-hosted per NEAR catalog as of &lt;time&gt;; NEAR gateway receives
plaintext; attestation not verified by Seraph; no end-to-end encryption".
Evidence is intercepted-transport tests only: no live NEAR call, provider
availability, price or model quality is established.

The Model card ([#1280](https://github.com/seraph-quest/seraph/issues/1280)
slice 1) is **Shipped** as part of the Settings redesign below: Settings opens on the **Model** tab,
whose first element names chat's state in plain words with one button, and
**Allow and turn on chat** saves the operator's own tick (never pre-ticked) on
the unchanged stored slot without re-entering the key, runs the free catalog
check, then only the missing chat checks whose cost was shown before the
click. The previous tab content sat in one closed "Advanced and diagnostics"
fold until #1280 PR 3 moved it: the screenshot folder and reports to
Automation, and the raw runtime, route, NEAR slot, OpenRouter, cost ledger and
canary output to closed Diagnostics folds; the Model tab now shows the card
plus one-line Screenshot analysis and Memory search rows (memory search says
plainly that no embedding model is usable; it has no turn-on control). See the
[Current App Guide](./12-current-app-guide.md#settings-tabs-1280). Blocked chat messages are provider-neutral and the WebSocket error frame
carries `code`, `recovery_action` and `settings_section`, rendered as an **Open
Settings** button; the status line names the effective route ("Chat is using
DeepSeek V4.1 Flash via NEAR.") and is omitted whenever the full readiness
(route, proofs, chat checks) would block the turn. Since #1284
([ADR-037](./decisions/037-no-local-cost-limits.md)) the card has no budget
step or input and no month, overrun or budget state: ready reads "$X used this
month." and Details says "Spending limits are set in your NEAR account." No
consent or check semantics changed. Evidence is component and
intercepted-transport tests only. See the
[app guide](./12-current-app-guide.md#the-model-card-1280).

The Settings redesign ([#1280](https://github.com/seraph-quest/seraph/issues/1280))
is **Shipped**: all of its slices are on `develop`, the last in
[#1487](https://github.com/seraph-quest/seraph/pull/1487). Its slices, in order:

- **Tabs (slice 2).** 17 tabs became six: Model, General, Accounts,
  Automation, Extensions and Diagnostics. Settings always opens on Model.
  Every old section id (including `artifacts`, `model` and `policies`) still
  opens the tab that now holds the panel and keeps it in view under a sticky
  tab bar while panels above it load.
- **Diagnostics folds (PR 3).** The screenshot folder and reports moved to
  Automation. The raw runtime host, model routes, NEAR slots, Retired
  OpenRouter, cost ledger and capability checks moved to closed Diagnostics
  folds whose content mounts only when you open them.
- **Accounts cards (PR 4).** Telegram, Calendar, Mail, GitHub, Forgejo,
  Moltbook and Desktop are each one card: a plain status line, at most one
  button, and the earlier controls unchanged under a closed Details. No
  request, payload or consent changed, and no card button gives consent.
- **Automation and Extensions cards
  ([#1482](https://github.com/seraph-quest/seraph/pull/1482)).** Workflows,
  Goal watches, Repo sandbox, Agent network, Screenshot folder, Background
  jobs, Reports, Skills, Find more and MCP servers follow the same card
  pattern. Card buttons only open Details on the right control or read
  again; none saves, switches, installs or gives consent. A failed read keeps
  the last state seen and says so. Extensions reads start only when you open
  the tab.
- **Final wording and chrome ([#1487](https://github.com/seraph-quest/seraph/pull/1487)).** On General, the operator
  session (who is signed in, when the session ends, Refresh and Sign out)
  sits under a closed **Session details**. "Policies" is now
  **Permissions**, with one plain line per option. The footer shows the real
  release version from `frontend/src/config/release.ts`, the tab bar text is
  12px, and the Settings window keeps one height on every tab, scrolling
  inside and fitting short screens; under 640px the tabs are one row that
  scrolls sideways. Chat timeouts on both the direct and the agent path, REST
  and WebSocket, and interrupted-stream errors name where the model runs
  (NEAR or your own server, read from the effective chat route after the
  failure, or "the model" when it can't be read) and point to Settings →
  Model; the sign-in error says "Sign in to Seraph before you chat."
  Background-job text, calendar prep, the research dossier, the Work Board's
  `openrouter_retired` and NEAR route texts, and the proposal and planning
  errors no longer name OpenRouter; they point to Settings → Model. Codes and
  identifiers are unchanged. Since #1284
  ([ADR-037](./decisions/037-no-local-cost-limits.md)) there is no budget row.

Evidence is component and intercepted-transport tests for every slice. The
Accounts, Automation and Extensions card slices also had mocked-API browser
checks at 1440, 1024 and 390 px in dark and light. The last slice (#1487)
passed the full CI run
([48468610995](https://github.com/seraph-quest/seraph/actions/runs/48468610995)),
an independent review and two delta reviews with every finding fixed, and a
browser check with fixtures at 1440, 1280×600, 1024×768 and 390×667 in dark
and light: the window keeps one height, the body scrolls under a one-row tab
bar, the version stays at the bottom, and deep links land below the tab bar.
Still to come: a run of the frontend and backend suites on the operator's
jupyter test host. See the [app guide](./12-current-app-guide.md#settings-tabs-1280).

## NEAR TEE vision slot and screen pipeline (ADR-035, #1147 PR4)

**Partial** until live operator use. The vision slot of the same `near_tee`
adapter analyses screenshots, disabled by default. The operator picks one
model from the closed ADR-035 vision allowlist (`z-ai/glm-5.3-flash`,
`Qwen/Qwen3.8-27B`, `Qwen/Qwen3-VL-30B-A3B-Instruct`,
`deepseek-ai/DeepSeek-V4.1-Flash-1017`; DeepSeek's absent readiness is
inferred from its attested, verifiable vllm record since #1167), sets limits, and grants a
**separate screenshot purpose consent**: enabling or changing the slot needs
both the plaintext-to-NEAR acknowledgement and an explicit acknowledgement
that screenshots reach the NEAR gateway in plaintext; the text slot's consent
never implies it, and an explicit `screenshot_plaintext_egress_acknowledged:
false` withdraws it (the slot stays saved and blocked). Saves use the same
witnessed CAS publication; a save that omits a slot keeps it. Only enabled
slots with current consent lift a revocation.

The catalog check requires the image input modality for the vision slot,
records NEAR's `structured_outputs` feature and a listed per-image price (for
display; no cost bound since ADR-037). Capability checks for the slot are `vision`,
`structured_output`, `health` and `latency_ms` (mechanics only). The
`structured_output` check sends an image in the runtime's effective request
mode (strict json_schema or prompt-JSON) and its proof records that mode;
dispatch with a current proof of another mode is blocked
(`near_tee_vision_structured_proof_mode_mismatch`). The effective mode is
json_schema when the receipt lists `structured_outputs` or, when NEAR's catalog
omits it (#1167), when a current passing json_schema proof exists that no
newer failed json_schema check contradicts (a failed check records its mode;
the slot then needs a prompt-JSON check): the check
endpoint accepts `structured_mode: "json_schema"` for that (Settings: **Run
JSON-schema structured output check**; `prompt_json` is refused with
`near_tee_vision_structured_mode_conflict` while the catalog lists the
feature). Without either the slot uses prompt-JSON (fail closed); the proof
does not expire by age (#1178), and a profile or credential change returns the
slot to prompt-JSON until a new check. Settings
reports `structured_output_basis` (`catalog`, `capability_proof` or none). Each
screenshot is one request of at most 8 MiB: the canonical id with
`x-no-aliasing: true`, the image as a base64 data URL `image_url` part, and
`response_format` json_schema when the current receipt lists
`structured_outputs`, otherwise the prompt's strict-JSON instruction; both are
parsed by the strict `seraph.screenshot_analysis.v1` contract, and reasoning
fields are never parsed as the answer; parsing runs inside the lease so the
route receipt records an invalid answer as failed. An image larger than 2048 px
on its long side or 4 MiB is re-encoded for NEAR as metadata-free JPEG
(quality 85, long side 2048); the stored capture is unchanged and the status
records original and sent dimensions only. Input is estimated conservatively
on the sent image (one token per 28×28 pixel patch plus the prompt) and a
request over `max_input_tokens` is blocked before contact, as is a slot
timeout above the background job budget minus the billing window and a 10 s
margin (94 s by default). It runs on the
shared broker at screenshot-background priority (below chat, serial bound one)
with NEAR billing inside the lease; a missing cost is recorded as "not priced
yet" and blocks nothing. Invalid output, an echo mismatch or an
empty answer record the cost and record a failed analysis; policy, consent,
receipt, size and proof denials record a blocked analysis with no contact.

Uploaded daemon captures and screenshot-folder images share the path: pending
→ NEAR vision analysis by the existing background job → digest record →
end-of-day report, whose model label comes from the effective route and catalog
receipt. Background analysis starts only when the operator chooses provider
`near_tee` in the screen-analysis settings (`""` keeps it off while the slot
stays configured; `near_tee_vision_available` says whether it can be chosen).
Screen-analysis settings then report `provider: near_tee` with the slot
model, `daemon_cloud_provider: null` and `daemon_capture_handoff:
local_upload`; the daemon makes no cloud call. The cloud-backed `codex-local`
daemon OCR provider is removed (operator acknowledged on 2026-11-13, ADR-035):
Apple Vision is the daemon's only OCR provider, a `codex-local` setting falls
back to it, the CLI refuses the value and uploads reject it as
`local_analysis.provider` (422). Evidence is intercepted-transport tests only: no live NEAR call,
provider availability, price or analysis quality is established.

## NEAR TEE embedding slot and memory re-index (ADR-035, #1147 PR3d)

**Partial, blocked by default.** The `embedding` slot is implemented but
**fails closed** with `near_tee_embedding_evidence_required`: ADR-035 requires
source evidence that NEAR's `/v1/embeddings` endpoint and `/v1/billing/costs`
honour `x-no-aliasing` before the slot may dispatch, and the repository holds
none (the 2026-10-05 trust-boundary research and ADR-025's billing sources
cover chat completions only). The gate is a code constant that only a reviewed
ADR-035 amendment with dated source evidence may set; no setting, catalog
receipt or capability check clears it. NEAR's specialized-endpoints guide
(read by the lead 2026-11-13) documents OpenAI-format `/v1/embeddings` for this
model but says nothing about aliasing or embedding billing. Until then memory
recall stays lexical and NEAR receives no memory text.

The real catalog record for `Qwen/Qwen3-Embedding-0.6B` (lead's read
2026-11-13) has no `isReady` field and no dimension field. Since #1167 the
catalog check infers readiness for it as for the other slots (vllm, attested,
verifiable; basis `absent_flag_attested`, fixture-tested); the evidence gate
above still blocks dispatch.

Implemented mechanics (proven with intercepted transport and the gate lifted
in tests only): the slot takes `Qwen/Qwen3-Embedding-0.6B` from the closed
allowlist, a per-request input-token bound (conservatively one token per UTF-8
byte plus overhead) and batch size (1–64), and its own purpose consent
acknowledging that memory text reaches NEAR in plaintext. The catalog check
requires vllm, attested, verifiable, ready, text input and an embedding output
modality and enough context; the listed input and output prices are recorded
for display (how NEAR bills embedding output, per vector or per dimension, is
unsourced); a stated dimension is recorded. The
`embedding` capability check measures the vector dimension. Dispatch posts
`/v1/embeddings` with the canonical id and `x-no-aliasing: true` on the
`memory_embedding` route (background priority below chat) through the one
broker with billing readback inside the lease; a response model or dimension
that differs from the proof has its cost recorded and is not adopted; a missing
cost, or a response without a billing identity, is recorded as "not priced yet"
and blocks nothing.

Vectors live in a namespace keyed by provider `near_tee`, model, measured
dimension and schema, never mixed with older OpenRouter vectors. Recall uses it
only with current proofs and a completed index; otherwise search returns the
labelled lexical/degraded result without contact and new memories are not
embedded. After indexing, new memories and recall queries are sent to NEAR.
Completeness decays at write time: a failed NEAR-mode memory write, or a
committed canonical memory inserted without a vector, whose summary/content
is set, or that is reactivated, marks the namespace incomplete and recall
returns to lexical without anyone opening settings. Unit-of-work writes and
ORM `update(Memory)`/`insert(Memory)` statements are both observed (session
hooks, applied after commit; a rolled-back write never decays); SQL executed
directly on a connection is not. A Core update that sets `summary` decays even
if the value is unchanged (the prior value is not visible), so merges return
recall to lexical until the next re-index. A run that started before such a change never marks the namespace
complete (`near_tee_index_changed_during_run`). The index state file is
updated under a process lock and an exclusive file lock; the status
projection only reads it. A vector written for a new memory counts under its
`embedding_id`. Re-indexing is never automatic: an authenticated settings action with
a per-run consent and a finite item count (`max_items`; no spend cap since
ADR-037, an old client's `budget_microusd` is ignored) starts one durable job
(existing workflow job ledger) that embeds canonical memory in bounded batches,
checkpoints each batch, reports the amount spent, can be cancelled, resumes idempotently from the
namespace contents, removes rows of memories that are no longer active, and
records a verified local readback before success. More than 10,000 canonical
memories leaves the index incomplete (`near_tee_reindex_over_cap`); it never
completes. A batch NEAR has not priced is recorded as "not priced yet" and the
run continues; it no longer ends as `cost_liability` (#1284). No live NEAR call, price,
availability or embedding quality is established.

## Epic #736/#775 OpenRouter inference phase

**Retired (ADR-035, #1147 PR3a).** OpenRouter is retired by policy: selector,
caller context, effective policy, admission, contact-time accounting, the
governed transports, embeddings, screenshot vision, the capability-check
endpoint and screen-analysis provider selection deny new OpenRouter contact with
`openrouter_retired` and no fallback. Retained configuration, credential,
receipts, ledger rows, billing readback and manual settlement stay readable so
contacted liabilities reconcile. Lane limits moved to
a provider-neutral, versioned `inference_lane` (pure migration of retained
values, whose former deployment ceiling and reserve review are read past since
ADR-037, #1284; explicit witnessed publication that preserves the ledger and publishes a
route-scoped revoke of stored OpenRouter routes). Routes without a ready NEAR
TEE slot are blocked and say so in runtime status and Settings.
Provider-intercepted tests assert zero OpenRouter contact on representative
routes; this is **Partial** pending the NEAR slices. The text below records the
historical phase; its cost bounds, ceiling and overrun latch no longer apply
([ADR-037](./decisions/037-no-local-cost-limits.md)).

This section records the accepted ordinary OpenRouter inference phase and its
provider-free implementation contract. The ordinary route is the governed
OpenRouter gateway; CPU-local canonical state, storage, tools, and operator UI
remain usable without a local model server, CUDA, downloaded weights, or the VLM
wrapper. Missing key, consent, approved upstream, model-fabric bounds/proofs,
or budget is reported as blocked or configuration-required.
ADR-025 permits only the separate optional NEAR HTTPS text capability described
above; it retains its own explicit authority and shared accounting gates.

Purpose-specific OpenRouter setup remains **Partial** for operational
acceptance. Existing settings provides independent text, vision, and embedding
slots with per-purpose status/proof expiry, shared write-only credential,
deployment ceiling, and sole serial broker. Save uses witnessed revocation,
accounting review, and exact-revision activation; stale UI edits require
explicit refresh/review/re-save. Legacy reads preserve exact authority and
block incompatible slot projections until explicit save. Vector consumers use
current measured-proof namespaces and lexical degradation when the selected
index is unavailable. Provider-intercepted local receipts verify native chat,
screenshot, and vector execution with one active transport and retained charge
readback; actual provider availability, model quality, costs, and embedding
usefulness remain externally unverified. See the [setup guide](./12-current-app-guide.md#configure-the-openrouter-route-epic-736775).

Daily-use readiness ([#1068](https://github.com/seraph-quest/seraph/issues/1068))
is **Partial** on this branch: Settings (then "Models & OpenRouter", now the
Diagnostics tab's Capability checks fold, #1280; the Retired OpenRouter setup
fold was removed with the retired provider's UI, #1484) proposes chat-ready
text capabilities (`streaming`, `tool_use`), an explicit context window
decoupled from the output cap, dollar-denominated ceiling/request bound, a
selectable proof lifetime up to 24h, and one Prove route action whose canaries
are labelled as billed calls. Chat names the specific blocked reason (for
example `proof_expired:health` → Prove route) and the composer shows proof
expiry. Scheduled jobs that may call the text route stay ON by default with
per-job toggles and call estimates; a disabled job makes no model call and
reports `disabled_by_operator`. Chat distinguishes a mid-turn agent block
(earlier calls reached the provider) from a preflight block. The former $0.50
request bound and its overrun latch were removed by ADR-037 (#1284). Settings → Accounts → Telegram → Details pairs and grants transit
consent over the existing API. Offline tests intercept all inference; a real
OpenRouter session remains externally unverified. See the
[current app guide](./12-current-app-guide.md#daily-use-readiness-1068).

Deployment inference accounting remains **Partial**. Since #1284
([ADR-037](./decisions/037-no-local-cost-limits.md)) it records spend and
applies no cost limit: there is no spend ceiling, per-request reserve, monthly
period review, overrun latch or budget state, and spending limits are set in
the NEAR account. The canonical durable job repository owns one request record
per provider call (at-most-once execution, the consent revision rechecked at
contact, durable contact denial, the recorded charge), its UTC-month stamp for
display, and charges the provider has not priced yet, which hold nothing. Ledger totals
are sealed at schema version 2 on first start; an older build refuses them, so
rollback needs a database from before the upgrade. The existing remote broker remains the sole serial executor. Paid
execution on revisions containing the reviewed
[#1031](https://github.com/seraph-quest/seraph/issues/1031) repair includes durable
settlement and canonical readback before that serial lease is released; since
ADR-037 neither a missing charge nor a failed settlement write holds the
lease (the request record stays `contact_started`, so the operation is never
contacted again and restart recovery classifies it as an unknown effect). Scripted local receipts establish the
async/sync/stream ordering and preserve the recorded charge, deadline and
denied-contact proof, without external inference or provider-availability
claims. Paid egress requires a retained lifecycle witness outside root
snapshots. Since #1284 ledger continuity is display-only: a digest, totals,
witness or row mismatch no longer blocks inference. The writer reseals the
ledger from its current rows and appends a `history_gap` entry to the account
history, sealed by its single final persist (one witness write per
transaction; a writer that then refuses discards the reseal). The snapshot
reports `history_verified: false` with `history_gap_since`, shown in Settings
as "Spend history may be incomplete since &lt;date&gt;"; it does not return to
`true`. A database behind the witness (a newer witnessed revision or another
deployment) is never resealed and stays refused until `accounting-reconcile`
replays the retained checkpoint or the latest ledger is restored, since its
missing writes may record a started contact. The background
verifier reseals instead of latching. The deployment binding and the
provider-policy record are still verified and still block
(`provider_policy_continuity_unavailable`, a consent fence); restore and rebind
keep their "liability regression" refusals (a target that would drop or roll
back a request record, or a foreign or newer ledger), because those records
give at-most-once execution, and still carry spend history. Job status
`cost_liability` is no longer produced;
it stays readable for jobs already in it, whose reconcile control keeps
working, and settling them is optional. Approval resume no longer compares the
declared `budget_digest`; admission still records it (the digest of the
declared budget, normally none) as part of the idempotency binding.
Settings exposes an optional "record the charge" action for one request, marked
externally unverified, that only records a charge. A new UTC month needs no
review. Stable profile root binding and witnessed policy epochs prevent
archived egress reactivation (a consent fence). After a local workspace root move, the stopped
local stack rebinds with `./manage.sh -e dev local accounting-rebind`
([#1277](https://github.com/seraph-quest/seraph/issues/1277)). Live
provider charges and managed Docker mount operation remain unverified until
separate operator-authorised operational receipts exist.

The Constitution's standing
[no-evals and provider-free implementation boundary](./00-project-constitution.md#no-evals-and-provider-free-implementation)
applies to all development and acceptance, including Cordis and self-improvement.
No eval or inference call is authorized by an unverified quality label or a
historical receipt; ordinary isolated regression/security tests and local
effect/readback remain required. Ordinary approved product tasks retain their
existing inference permissions.

The implementation merge gate is local provider-free validation: deterministic
tests, intercepted transport tests, static/configuration checks, and negative
boundary receipts. No paid OpenRouter/provider/GPU/VLM/Telegram/live-canary call
is required for implementation, local tests, health collection, or merge. Live
provider quality, embedding, and edge/media receipts remain optional operational
evidence and are explicitly unverified until an operator-authorised canary
provides them. On an open integration branch, the reviewed Epic PR remains the
path to shipped `develop` truth; after that merge, this section describes the
shipped route. GPU/VLM entries below remain historical baseline evidence unless
they are explicitly marked as historical migration behavior.

The final integration branch also provides the managed, keyless health receipt
command `./manage.sh -e prod health --format json`. It writes only redacted
logical receipts under `operator-receipts/epic-736-health/`, makes no provider,
GPU/VLM, speech, or connector calls, and records unprobed live evidence as
`skipped`/`degraded` with recovery guidance. The writer uses #742's canonical
production workspace resolver and rejects symlink or ambiguous roots. Source-
contract checks are evidence of the checked revision, not claims of live
execution or competitive superiority. Receipt schema v2 labels each check as
static, configuration, integration, external-unverified, or excluded; the
stable #771 evolution IDs and #754 comparator coverage remain explicit excluded
checks outside Epic #736 closure. The operator cancelled harness-improvement
and comparative evaluation campaigns on 2026-10-06; #771 is closed as not planned,
not delivered. Historical inactive evolution bookkeeping and deterministic
mechanics receipts are not candidate-quality evaluation or harness-improvement
proof. External usefulness remains unverified; ordinary regression and security
checks remain required.
Required child criteria map #750 conversation identity/outbox, #748 native
software, #749 paired edge, #752 Telegram transport, and #755
capability-pack lifecycle; #751 audio capture/decode/persistence and the
optional voice readiness check are explicit exclusions since voice input was
retired (#1179). Static source checks
are informational; each behavioral gate requires one current schema-v1,
ownership- and revision-bound child receipt under the server-resolved,
server-owned `operator-receipts/epic-736-child-evidence` directory. Receipt
files and directories must be private to the health process user; caller-
selected `--child-evidence` paths are rejected. Missing, malformed, stale,
tampered, wrong-revision, or ambiguous evidence is visibly `unknown`/`degraded`
with exit 2, and a child-reported non-pass result, including `failed`, is
visibly `degraded` with exit 2; hard configuration or static failures remain
`failed` with exit 4. Source presence cannot satisfy behavior.

Integrated #753 provides authenticated local canonical-memory export, deterministic
rebuild, tombstone-aware additive restore, and operator-visible recovery status;
the owning guide records its bounded SQLite proof and remaining StrategyDelta,
multi-process, production-restore, and semantic-quality limits. This bounded
implementation is present on `develop`; the broader recovery/quality claim
remains **Partial**. The [5 October baseline](/research/seraph-capability-baseline-2026-10-05)
separates released main, integrated programs and current test failures. The
[capability roadmap](./23-guardian-capability-roadmap.md) defines the accepted
bounded sequence; this page owns its implemented scope and remaining limits.
Neither the roadmap nor merged source upgrades comparative evidence claims.

The bounded #920 profile adds neutral paired Telegram task notices, explicit bounded
status review, exact pending-approval denial and original-attempt cancellation.
Nonce consumption and each canonical decision/intent share the same writer;
delivery ambiguity and native cancellation uncertainty remain separate Unknown
states. Provider-free SQLite/HTTP and managed cockpit receipts validate this
**Partial** implementation. Availability requires the installed reviewed program
revision. Live Telegram remains unverified; see
[Presence and Reach](./04-presence-and-reach.md#paired-telegram-task-controls-branch-local-920-partial).

## Legend

Paired-channel Task capture ([#1022](https://github.com/seraph-quest/seraph/issues/1022))
is **Partial**. A paired Telegram `/task` message creates one review-only Task
that can be inspected, paused, resumed or cancelled from Telegram and continued in
the cockpit; unpaired senders and replayed provider events create nothing. Voice input
(push-to-talk, the audio ingress API and worker, and the audio route) was
removed by operator decision on 2026-11-14
([#1179](https://github.com/seraph-quest/seraph/issues/1179));
[ADR-033](./decisions/033-governed-optional-audio-route.md) is retired. Existing
audio DB rows are kept unused; no audio capture, transcription or audio-sourced
Task can be created. Channel origins
and output links are signed with a key derived from the workspace vault key
(explicit `CAPABILITY_JOURNAL_SECRET`/`OPERATOR_AUTH_SECRET` overrides), so stock
deployments need no new setting. Live Telegram,
provider and native capture operation remain unverified. See the
[current app guide](./12-current-app-guide.md#local-cockpit-interaction-boundaries).

- `[x]` shipped on `develop`
- `[ ]` not fully shipped on `develop`
- in-flight branch work should be tracked in open PRs, not in this file

When this file is updated on an open feature branch, it reflects the intended post-merge `develop` state for that branch. Until merge, the open PR and its validation are the live integration truth.

High-risk strategic wording in this status page remains governed by [19. Strategy Claim Ledger](/research/strategy-claim-ledger).

## Current Snapshot

Scoped connected-source synchronization is **Partial**: bounded Python source
synchronization and related-source Mail/Calendar preparation are implemented;
real-account operation and native macOS execution remain unverified. It requires existing operator
ownership enrollment and uses explicit metadata grants,
one fixed scope and canonical root reservation per connection, encrypted page
cursors with complete-page adoption/readback, fifty metadata items/three pages,
ten separately selected private reads, and original-grant recovery/revocation.
Physical-only cleanup preserves OAuth-bearing effect uncertainty and exposes
old unresolved roots separately from connection capacity. Linux and Darwin
lifetime witnesses use a closed native ABI contract; Darwin fixtures do not
establish native macOS execution. Fresh acknowledged scope generations can
rebind current versioned items without renewing old jobs or citations. Existing
native Mail reply and Calendar preparation tasks accept explicit related-source
selection/use acknowledgment (three connections, ten unique citations), require
the same original Goal, and revalidate source authority before primary contact
and final adoption. Related private bytes/references stay out of model requests;
local results contain only classified refs, coverage/freshness and `no_learning`.
Disposable SQLite,
local HTTP and separate-process checks establish mechanics;
they do not establish real-account or production usefulness. See the
[owning contract](./12-current-app-guide.md#scoped-connected-source-synchronization).

- [ ] #914 reviewed public evidence pipelines remain **Partial**: one fixed
  native public browser → deterministic CPU dossier → local plain-text report
  chain, exact plan review, an original finite deadline and attempt counters,
  independently verified artifact handoffs, durable authority freezes,
  liability-preserving source revision and exact uncertain-request recovery.
  The October 3 managed CPU-host journey used actual operator authentication,
  real public-network Chromium execution and both CPU leaves, with durable
  input consumption, unchanged deadline and API/UI report readback.
  Model planning, arbitrary DAGs, publication and PDF/CSV export are outside
  this capability. See [Current App Guide](./12-current-app-guide.md#reviewed-public-evidence-pipelines-914-branch-local-target)
  and [ADR-010](./decisions/010-reviewed-artifact-pipelines.md).
- [ ] Epic #883 M6 #889 reviewed-procedure v2 adds exactly three
  fixed templates (`public-browser-check`, `watch-and-public-browser`, and
  `selected-meeting-prep`) with registered native leaf capabilities, at most
  two steps/300 seconds, copied server-owned executable inputs, exact source
  proof, five-minute install approvals, explicit package review/activation,
  manual invocation, and finite governed public/watch schedules. Owner/session
  fences, exact unknown-request retry, native readbacks, explicit
  `no_learning`, quiet-hours and finite goal-budget admission, and CPU-host
  optional-dependency behavior are part of the capability. This remains
  **Partial**: October 1 managed CPU-host public-browser execution
  and twelve native vertical tests establish bounded mechanical execution,
  and live response-loss recovery passed independent review and focused
  validation. Live Calendar/model usefulness and production proof remain
  **external-unverified**. See [Current
  App Guide](./12-current-app-guide.md#reviewed-procedures-v2-m6-889-branch-local-target).
- [ ] Epic #883 M4 #887 is a bounded repository-repair capability:
  selected-source inspection, explicit code-egress consent, one governed
  `strategist_agent` proposal, exact patch approval, and staged test/readback
  evidence with `no_learning`. The server-owned selector offers a disabled
  local host-user runner by default plus optional strict Docker rootless and
  existing-daemon rootful profiles; every local job requires the exact
  `local_host_execution` approval and is presented with no isolation guarantee.
  Missing or drifted readiness blocks the selected backend without fallback;
  legacy `engineering.repo-change.v1` remains strict rootless-only. One
  durable `repo-repair-execution` slot spans Goals and recovery, remote
  inference is released before approval/test dispatch, and one absolute
  deadline covers staging through publication. Cancellation or unproven
  cleanup/readback/publication remains recoverable on the same job/attempt.
  The final native verifier covers one local API journey, two approved Goals
  sharing one physical native worker, same-job API cancellation with fresh
  reconciliation, staged readback/cleanup, source/.git preservation, and
  `no_learning`; its deterministic transport is intercepted. Local execution
  intentionally has no OS confinement. Intercepted transport and executor
  mechanics do not prove live provider use or Docker resource enforcement.
  Provider and account usefulness remain **external-unverified**. This remains
  **Partial** and is not Shipped
  `develop` truth. See [Current App Guide](./12-current-app-guide.md#governed-repository-repair-m4-887-branch-local-target).
- [ ] Epic #899 milestone #912 adds a **Partial** Node repair capability with
  explicit installed-runtime, approval and recovery boundaries. Availability
  requires the installed reviewed program revision.
  [Optional Node Repository Repair](./optional-node-repair.md) documents the
  installed runtime and exact host approval boundary. ADR-007 accepts one
  inspected Node/npm profile behind the existing repair journey. Authenticated
  JS and TypeScript durable-job tests exercise real direct Node build/test
  execution, exact host approval, artifact hash readback and `no_learning`;
  their model transport is intercepted. Native supervision is explicitly
  Linux x86_64 only and blocks other selected-profile platforms while the core
  and Python default remain usable. Local Node has no OS isolation or enforced
  CPU/memory/PID guarantee. These receipts do not establish Mac Node parity
  or live-provider behavior.
- [ ] Bounded calendar meeting preparation adds write-only encrypted setup, verified calendar selection, finite event/model consent, a goal-linked Todo task, governed brief synthesis with two fresh event reads, and verified plaintext artifact inspection. Finite observation schedules propose deduplicated Triage tasks for review without calling a model. This remains **Partial**; live Google/model usefulness remains external-unverified without an authorized canary. See [Current App Guide](./12-current-app-guide.md#bounded-calendar-meeting-preparation).
- [ ] M7 #890 adds a bounded Gmail readonly path: encrypted owner/session-bound setup, explicit source and model consent, opaque message bindings, governed hourly or six-hour metadata watches, finite Goal quiet-hours and period-wide notification caps with visible coverage-blocked recovery, and private reply drafts with two source reads, one governed OpenRouter admission, encrypted artifact/readback, exact-key recovery, and `no_learning`. The bounded reply intent remains a local 0600 plaintext typed-input residual; source bodies and drafts stay encrypted and private, with no provider draft or send operation. This remains **Partial**. Focused SQLite and intercepted-transport receipts cover the mechanics; CPU-only/keyless OpenRouter operation, real Google-account usefulness, and paid-model canaries remain external-unverified. See [Current App Guide](./12-current-app-guide.md#bounded-gmail-source-watch-and-reply-drafting-m7-890-branch-local-target).
- [ ] Bounded public browser tasks add typed input creation, finite HTTPS navigation/extraction, a single browser-task context lane, durable action and readback receipts, and explicit no-learning outcomes through Work. Current goal budgets narrow the fixed request, action, output, and runtime limits. This remains **Partial**; local browser mechanics and production transport have separate validation receipts; authenticated browsing and general computer use remain excluded from this capability. See [Current App Guide](./12-current-app-guide.md#bounded-public-browser-tasks).
- [ ] Calm cockpit sections and the canonical-memory inspector provide bounded Home, Inbox, Work, Goals, Library, and Connections navigation. Home adds one authenticated six-section metadata snapshot with 20 items per page, original-cutoff pagination, explicit degraded/Unknown states and exact owning-inspector navigation. Historical method metadata and passive programme digest timing establish no execution readiness; full private-source checks remain in the owning inspector. Focused component and retained authenticated API-consumer receipts verify local bindings, without claiming a new browser journey or live external usefulness. Owner-session-scoped literal memory reads expose redacted provenance and explicit history; canonical controls retain the distinction between ordinary correction, reviewed task learning, archive/redact, and acknowledged deletion. This remains **Partial**; see [Current App Guide](./12-current-app-guide.md#cockpit-navigation-and-canonical-inspector).
- [ ] Plain cockpit names (#1368): user-visible headings say **Decisions** (Inbox), **Tasks** (Work board), **Memory**, **Permissions** and **Selected item** instead of internal terms, and the status popover folds each item's source endpoint under **Details**. Code identifiers, API routes and test ids are unchanged. Component tests cover the wording; it was checked only in the offline fixture preview. This remains **Partial**; see [Current App Guide](./12-current-app-guide.md#cockpit-shell-layout-1172).
- [ ] Reviewed source-change follow-up is a bounded local capability: the goal budget and source-watch cadence feed an owner-scoped Guardian inbox; verified material packets can become one Triage Work Board task through an explicit, idempotent decision. General autonomous operation and live external/provider usefulness remain Partial; see [Guardian Intelligence](./05-guardian-intelligence.md#reviewed-goals-and-the-source-change-inbox).
- [ ] Reviewed public opportunity judgments extend that Inbox with finite Goal policy, immutable public excerpts, one governed native strategist request and exact SHA256 citations. Fixed read-only browser/report plans add bounded generation, separately acknowledged automatic Triage staging, exact Work preview and explicit acceptance through existing native execution. Managed receipts cover browser readback, automatic CPU reports, silent staging, verified cancellation and same-workspace Unknown recovery with unchanged liability. Accepted review corrections preserve current authority, original output integrity and cleanup receipts. Judgment, planning and these executions retain `no_learning`; general proactive learning and live external/provider usefulness remain **Partial**. See [Guardian Intelligence](./05-guardian-intelligence.md#reviewed-read-only-opportunity-plans).
- [ ] Reviewed opportunity feedback and reversible preferences add explicit append-only judgments, one bounded provider-free CPU recommendation, separate literal memory adoption and rollback. Two current verified Helpful outcomes can order eligible blueprint offers for display; two exact-watch Not helpful judgments can suppress optional candidates while source reads continue. Delivery, acknowledgment, unjudged work and task success supply no inferred vote. Current source/outcome/population checks and private-memory retrieval isolation constrain every adopted effect. Generalized learning, measured usefulness and live external/provider usefulness remain **Partial**; see [Guardian Intelligence](./05-guardian-intelligence.md#reviewed-opportunity-feedback-and-reversible-preferences).
- [ ] Home first run (#1368): when every Home section is confirmed empty on a single-page snapshot and the shell shows no pending approval, one calm state, "Nothing was waiting when Home updated" with the snapshot time, whose action is **Get your first result**; a degraded, blocked or unavailable section is never folded into it. Home reads its first page again each time it becomes active again and when the shell's approvals list shows approvals the snapshot lacks. Confirmed-empty sections among others are one short line, the duplicate **Open …** row appears only when Home could not load, and the header says when Home was updated. Component tests and the offline fixture preview cover it. This remains **Partial**; see [Current App Guide](./12-current-app-guide.md#cockpit-shell-layout-1172).
- [ ] Guided first-result setup is **Partial**, available with the installed reviewed program revision: Home connects a local goal snapshot or public-source baseline plus snapshot to authenticated typed tasks, real dispatcher execution, canonical storage, and explicit verified artifact opening with `no_learning`. Owner/session-scoped activity records retain progress; manual-only public watches start with scheduled jobs disabled and are paused after observation. The managed keyless local journey and disk artifact digest are verified; live public-source usefulness remains externally unverified; see [Guided First Result Setup](./first-result-setup.md).
- [ ] Unified attention and recovery is **Partial**, available with the installed reviewed program revision: bounded Home attention opens exact task approvals and owning unknown-effect readback in the existing Work inspector, with owner-root-scoped return context and read-only recovered history. Rendered Warsaw approval, denial, cancellation and expiry exercise actual ASGI/SQLite records; same-database app recreation and GET-only readback converge the same original attempt without replay. API timestamps carry UTC offsets. Expiry, revocation and changed goals block task adoption without losing settled-effect truth. These intercepted mechanical receipts use explicit test-only external permission and do not establish production GitHub write-consent creation, managed-host API restart, or live external usefulness; see [Attention and Recovery](./attention-recovery.md).
- [ ] Stable operator ownership and exact read-only recovery remain **Partial**, available with the installed reviewed program revision: private device continuity can link explicitly selected records across new execution roots, while prior grants, effects and ambiguous legacy ownership remain blocked. Actual authenticated local snapshot execution, selection, fresh empty intent and evidence recall are covered by integrated tests and a managed browser/API/file receipt; prior authority is never restored by availability. See [Operator ownership and recovery](./19-operator-ownership-and-recovery.md).
- [ ] Conversation dock ease of use (#1368): a multi-line composer (Enter sends, Shift+Enter adds a line), Markdown rendering of Seraph's replies with no HTML injection and http/https/mailto links only, plain speaker labels, starter messages in an empty thread, dated names for untitled threads, a single quiet line when Seraph is idle, and a plain-language welcome. Component tests and the offline fixture preview cover it; no live turn was sent. This remains **Partial**; see [Current App Guide](./12-current-app-guide.md#cockpit-shell-layout-1172).
- [ ] Local task evidence working sets remain **Partial**, available with the installed reviewed program revision: canonical citation references, verified output lineage, exclusion and exact rendered-packet adoption use owner/task/goal/revision checks. Recovered history is read only; private and historic source egress stays blocked for generic strategist use. Focused API, SQLite, artifact and inspector checks establish local mechanics, not live provider usefulness. See [Task Evidence Working Sets](./task-evidence-working-sets.md).
- [ ] Cockpit shell layout (#1172): an always-visible conversation dock, a "Needs you" rail, one status popover whose non-ready items say why and link to the fix, and a More menu for rarely used controls. Fixes the empty Goals canvas, the stale chat model and version labels (now from `effective_runtime` and a live `build_id`), and shows expected configuration (daemon off, an operator scope the observer has not refreshed yet) as not-a-fault, while `/api/observer/state.data_quality_reason` lets observer source errors raise a warning. Focused component tests cover the fixes; visual checks used an offline fixture preview only. This remains **Partial**; see [Current App Guide](./12-current-app-guide.md#cockpit-shell-layout-1172).
- [ ] Cockpit type and control floor (#1368): one sans type system from local system fonts (no Google Fonts request, no pixel body font), nothing under 12 px, Settings and modals in the same face as the shell, and no browser-default buttons, inputs or selects. A stylesheet test holds the floor; visual checks used the offline fixture preview only. This remains **Partial**: the component kit covers only Settings, Home and the conversation dock so far; see [Current App Guide](./12-current-app-guide.md#cockpit-type-and-control-floor-1368).
- [ ] Cockpit component kit (#1368): `frontend/src/components/ui/` (Button, Field with Input/Select/Textarea, Pill and ToneDot, Card, Fold, EmptyState, LoadState) draws the controls of Settings, Home and the conversation dock, using only theme tokens defined in dark and light; the Settings layout helpers keep their names, props and test ids, and the unused `PixelBorder` is deleted. Component tests cover each piece; it was not checked in a live managed cockpit, and the other sections have not moved onto it. This remains **Partial**; see [Current App Guide](./12-current-app-guide.md#cockpit-component-kit-1368).
- [ ] Work New task menu (#1368): Work opens on the board with one **New task** button whose menu lists the kinds of task from `GET /api/work-board/task-types`, a read-only, authenticated projection of the Work Board capability registry (`REGISTERED_CAPABILITIES`, plus the authored-package namespace and the hand-written board task). Each entry has a plain name and one line, opens the same form its old button opened, and is shown with a plain reason when it can't start (a registry block, or the typed task planner not running). The menu has keyboard support and kit loading, error-with-retry and empty states. Backend tests compare the list with the registry itself and cover auth and no writes; component tests cover the menu. It was not checked in a live managed cockpit. This remains **Partial**; see [Current App Guide](./12-current-app-guide.md#work-one-new-task-menu-1368).
- [ ] Connections: what's connected (#1368): the Connections section opens on one row per account or connection from the existing status endpoints (Telegram, Calendar, Gmail, GitHub, Forgejo, Moltbook, SDK connectors, and the desktop app from the continuity read Connections already makes), each with a status pill, one plain line in the Accounts cards' own words (`lib/accountStatus.ts`, shared with the cards) and one **Open in Settings** action to that account's card. Each row fills in as its own source answers (no time limit) and keeps its last answer during a refresh, it reads on open and on Refresh only (never disabled; a new read aborts the old ones without reading a body), not shown when you're signed out (a degraded sign-in check still shows it), shows **Couldn't check** per failed source, an error with **Try again** when none answers and, once every row has answered, an empty state that opens Settings → Accounts. A test ties its sources to the Settings → Accounts cards. Permissions, Seraph's presence, the desktop shell with Telegram capture and the inspector are closed folds below it; Windows mode is unchanged. Component tests cover the readers and the list; it was not checked in a live managed cockpit. This remains **Partial**; see [Current App Guide](./12-current-app-guide.md#connections-whats-connected-1368).
- [x] Voice input removed (#1179, operator decision 2026-11-14): the push-to-talk control and the dock's "Voice input" section, `/api/audio/*`, the audio ingress worker, the `audio_ingress_cleanup` job, the audio documentation settings endpoints and UI and the audio effective grants are gone; [ADR-033](./decisions/033-governed-optional-audio-route.md) is retired. The audio tables and their rows are kept unused, with no destructive migration. Startup removes any recordings left in the fixed default quarantine directory `realpath($TMPDIR)/seraph-audio` once, best effort, refusing symlinks. #1484 removed the dead OpenRouter audio documentation reader, staging and review code; startup still releases settled historical staging, tested against directly written historical rows. See [Current App Guide](./12-current-app-guide.md#local-cockpit-interaction-boundaries).
- [ ] Permissions (effective grants) stay readable with a NEAR TEE slot configured (#1368): the `provider_policy:near_tee` row reports flat per-slot limits instead of a nested object that made the cockpit discard the whole inventory, the inventory lists a provider row with a non-scalar limit as unavailable instead of returning it, and the panel says in plain words when a request timed out. Backend and component tests cover it; it was not re-checked in a live cockpit. This remains **Partial**; see [Current App Guide](./12-current-app-guide.md#permissions-in-connections).
- [x] Seraph is usable today as a real guardian workspace with a browser cockpit, memory, screen awareness, proactive behavior, and a real action layer.
- [x] Public docs target the `v2026.6.30` app era; the published GitHub Pages site updates only after a `main` push touches `docs/**` and the Pages workflow succeeds.
- [ ] Grants inventory follow-ups (#1368): each provider policy row is checked on its own against the cockpit's bounds, so one bad row is left out (with a logged warning naming the failed check) while the NEAR TEE egress revoke and other grants stay; rows must be the provider owner's own (`provider_policy` kind and id) and offer **Revoke** only when the configuration is ready; the grants panel sets no request time limit and offers **Stop waiting** instead. Backend and component tests cover it; it was not re-checked in a live cockpit. This remains **Partial**; see the Connections grants section of the [Current App Guide](./12-current-app-guide.md).
- [x] The live truth surface is now `docs/research/` plus `docs/implementation/`, while the GitHub Project, issues, and PRs carry active execution state.
- [x] Trust Boundaries, Execution Plane, and Runtime Reliability have strong foundations on `develop`.
- [x] The target product shape is now a power-user guardian workspace, not a village-first shell.
- [x] The guardian workspace is the only supported browser shell; the village/editor line is removed from the active repo path and should not be revived.
- [x] The workspace now exposes capability discovery, starter packs, workflow history, step records, typed artifact-to-workflow handoff, truthful checkpoint branch control, branch-family supervision with latest-branch continue/open-parent controls, parameterized replay, reload continuity, a searchable capability palette, capability preflight/autorepair, a separate Activity Ledger window, a denser operator terminal, live operator feed, saved runbook macros, active triage, evidence shortcuts, workflow step-focus rows with direct step/output handoff, branch-origin and failure-lineage debugger rows with best-continuation control, family-history comparison plus family-output reuse/output-comparison rows, denser ancestor/peer/failure-lineage follow-through actions, direct family-row checkpoint drill-in and family-row step-recovery controls on best-continuation and related family rows, explicit workflow output-history plus checkpoint-history plus lineage-event debugger rows, verified artifact source-run plus related-output follow-through with explicit unresolved-state fallback, artifact source-run open/continue plus source-failure or related-output comparison shortcuts across evidence/output/inspector panes, direct triage failure-context and recovery controls, keyboard-first inspect or approve or continue or redirect or failure/recovery/workflow/output/best-continuation/comparison plus artifact inspect/plan/source/failure flows, and explicit continue/open-thread controls instead of leaving those as implicit operator knowledge.
- [x] Seraph now also has a first adapter-backed external evidence path: typed source adapters, normalized evidence bundles, executable public-web discovery/page/session reads, and explicit degraded managed-connector truth instead of leaving source routines to infer execution from inventory alone.
- [x] Seraph now also has a first connector-backed authenticated source-mutation planning path: typed write contracts, scoped approval metadata, and a native mutation-plan tool can explain privileged source writes without pretending every configured connector already has an executable runtime route.
- [x] Seraph now also has a first connector-backed authenticated source-read path: when a managed connector is enabled, configured, and matched to a live MCP runtime, Seraph can normalize repository, work-item, and code-activity evidence through the same source-evidence contract instead of leaving authenticated providers permanently stuck in inventory-only degraded mode.
- [x] Seraph now also has reusable connector-first source review routines: `plan_source_review`, bundled daily/progress/goal-alignment starter packs and runbooks, mixed-source review plans that stay provider-neutral, and explicit degraded-step truth instead of forcing each external review flow into bespoke provider glue.
- [x] Seraph now also has a first connector-backed authenticated source-action and report workflow path: managed adapters can execute bounded `work_items.write` plus `code_activity.write` actions with action-scoped approval and audit metadata, including PR-native create or review flows with fixed-argument guardrails, and `plan_source_report` can compose provider-neutral review plus publication flows against work-item or pull-request activity contracts instead of forcing bespoke provider-specific report pipelines.
- [x] Seraph now also fails closed on field-scoped secret-reference injection and connector-backed authenticated mutation payloads: tool metadata surfaces explicit `secret_ref_fields`, runtime secret refs only resolve on declared injection-safe fields, and managed write actions reject undeclared payload keys instead of forwarding arbitrary connector arguments.
- [x] Seraph now also binds managed background-process recovery to the originating session: process list, output-read, and stop surfaces fail closed outside that session instead of leaving long-running helper recovery broadly discoverable.
- [x] Seraph now also runs direct command and managed background-process execution inside disposable worker roots outside the workspace, requires explicit credential-egress allowlists before secret-bearing MCP execution can cross a connector boundary, and keeps delegated/workflow/operator trust receipts truthful about connector-egress plus branch-handoff partitions instead of flattening them back to a generic session surface.
- [x] `docs/implementation/11-world-class-strategy-delivery.md` now translates the world-class strategy into delivery rules, while active execution remains in the GitHub Project, issues, and PRs.
- [x] Seraph now also has a governed self-evolution loop for declarative capability assets: `/api/evolution` plus `propose_capability_evolution` can generate review candidates for skills, runbooks, starter packs, and prompt packs, persist review receipts inside the managed workspace package, and block semantic drift or privileged prompt-surface expansion before anything reaches human PR review. *(Historical note: prior eval-scoring language is superseded by the standing [No Evals](./00-project-constitution.md#no-evals-and-provider-free-implementation) boundary; `backend/src/evals/` is retired under `#1521`.)*
- [x] Governed self-evolution receipts now also carry explicit change summaries and review-risk notes, so saved candidates and PR drafts explain why a variant still needs human review instead of only returning raw blocked/pass constraints.
- [x] Governed self-improvement now also blocks obvious preference-collapse drift, carries explicit canary-only and rollback-ready benchmark-gate receipts on saved candidates, and exposes recent saved proposal receipts through the operator benchmark surface instead of treating candidate generation alone as proof.
- [x] Seraph now also exposes a historical benchmark-proof surface: deterministic benchmark suite definitions for memory/workflow continuity, browser or desktop execution, planning or retrieval reporting, trust boundaries and safety receipts, M7 operator-cockpit legibility, and governed improvement are grouped into one operator-readable report. *(Historical record — the cancelled eval harness is retired under `#1521` in accordance with the standing [No Evals](./00-project-constitution.md#no-evals-and-provider-free-implementation) boundary.)*
- [x] Seraph now also exposes a dedicated guardian-memory benchmark surface: reasoning-heavy engineering-memory retrieval over workflow, approval, audit, artifact, and repo or PR continuity bundles, contradiction-aware ranking, selective-forgetting diagnostics, and operator-visible memory failure reporting now live in a named `guardian_memory_quality` suite instead of staying buried in flat runtime scenario lists.
- [x] Seraph now also has a first operator team control plane: the cockpit and operator API synthesize workspace governance modes, role inventory, usage rollups, runtime posture, review receipts, and approval/workflow handoff state instead of leaving team operations spread across settings, activity, workflow, extension, and continuity surfaces.
- [x] Seraph now also has a named M7 cockpit legibility proof lane: `m7_operator_cockpit_legibility` verifies readable operator receipts, control-mode-labeled approval/workflow/continuity controls, control-plane handoff legibility, trust-boundary reasons before recovery, and the `/api/operator/m7-cockpit-legibility-benchmark` report without claiming live usability superiority.
- [x] Seraph now also has a named cockpit operator-efficiency proof lane: `cockpit_operator_efficiency_benchmark` verifies thresholded inspect, approve, deny, pause, resume, retry, repair, branch, compare, revoke, and audit fixtures with action/time budgets, receipt coverage, baseline/no-regression policy, confidence-affordance proxy boundaries, and the `/api/operator/cockpit-efficiency-benchmark` report without claiming live usability or competitor superiority.
- [x] Seraph now also has a long-running workflow operating layer: the operator API and cockpit group active workflow supervision by thread, surface lead-run step focus and recoverability across multiple sessions, compact long-running state into explicit capsules, expose queue-state recovery guidance plus repair-ready or branch-ready or stalled or debugger-ready attention summaries, keep inspect/continue/failure-context/open-thread or next-step control available outside the currently inspected run, and add direct repair/open-branch/compare-output debugger follow-through. *(Historical note: earlier runtime-eval proof wording is superseded by the standing [No Evals](./00-project-constitution.md#no-evals-and-provider-free-implementation) boundary; `#1521`.)*
- [x] Seraph now also has a first workspace-level background-session substrate: the operator API joins session-owned managed processes, workflow branch-handoff bundles, and session continuity snippets so long-running work can be resumed from one continuity surface instead of reconstructing state from process logs, workflow rows, and recent chat separately.
- [x] Seraph now also has a first searchable engineering-memory surface for repositories and pull requests: the operator API groups workflow continuity, approval targets, audit receipts, artifact paths, and matched session snippets by shared reference instead of leaving engineering context fragmented across session search, workflow history, and source-action audit rows.
- [x] Seraph now also has an explicit operator continuity graph: the operator API links sessions, workflows, approvals, artifacts, notifications, deferred guardian items, and interventions through one evidence-backed graph instead of leaving those relationships implicit across background-session, timeline, and observer surfaces.
- [x] Seraph now also has a first background-continuity supervision surface in the cockpit: the operator terminal composes background sessions, engineering-memory bundles, and the continuity graph into one direct continue/open-thread/use-output/latest-branch/next-step lane instead of forcing long-running handoff across separate operator APIs.
- [x] Seraph now also has a first explicit guardian user-model substrate: the canonical world model infers interruption, communication, thread, and cadence preferences, carries grounded-versus-partial user-model confidence, and exposes evidence-backed preference-inference diagnostics instead of leaving those judgments implicit in raw memory plus learning bias text.
- [x] Seraph now also carries an explicit guardian restraint contract: guardian state exposes action posture, restraint reasons, user-model evidence facets, and user-model benchmark diagnostics; the operator API and cockpit surface that contract directly; and a named `guardian_user_model_restraint` suite proves continuity-aware user modeling, ambiguity-aware clarification, and restraint-before-action behavior.
- [x] Seraph now also has an operator-visible guardian-state surface: the operator API and cockpit expose synthesized confidence, intent resolution, judgment proof, judgment risk, and next-step guidance from the canonical guardian state instead of mirroring only raw observer fields.
- [x] Seraph now also has a historical workflow-endurance benchmark record: a named `workflow_endurance_and_repair` suite covered anticipatory repair planning, condensation-fidelity reporting, backup-branch visibility, multi-session endurance, and operator-readable failure taxonomy. *(Historical record — eval harness retired under `#1521`.)*
- [x] Seraph now also has a live workflow-endurance canary surface: `live_workflow_endurance_canary` and `/api/operator/live-workflow-endurance-canary` provide a replayable, audit-projected receipt for multi-session workflow handoff across delegated ownership, checkpoint branching, injected failure, repair, artifact comparison, approval preservation, trust-boundary drift blocking, and final audit trail while preserving the claim boundary that this is not a durable workflow engine.
- [x] Seraph now also has a minimal durable workflow state kernel: workflow runs, steps, safe checkpoint context, and retry or repair state persist into dedicated state tables with redaction for unsafe secret or authenticated checkpoint payloads; repository support and deterministic fixtures cover heartbeat and delegated artifact-review lifecycle receipt shapes; checkpoint resume reads durable state before audit projection; and `durable_workflow_engine_v1` plus `/api/operator/durable-workflow-engine` expose the bounded proof without claiming production crash recovery or a full distributed workflow engine.
- [x] Seraph now also has Batch BX durable-orchestration v2 receipts on top of that kernel: `production_durable_orchestration`, `durable_workflow_engine_v2`, and `/api/operator/durable-workflow-engine-v2` expose durable lease ownership, revision-guarded idempotent transitions, trigger dedupe, unsafe-resume recovery blocks, delegated-artifact adoption gates, and aggregate benchmark-proof visibility while preserving the boundary that this is not LangGraph-class durability, exactly-once external scheduling, crash-proof orchestration, or solved workflow parity.
- [x] Seraph now also has Batch CC recorded-live external-orchestration and crash-study receipts on top of the v2 durable-orchestration proof: `live_external_orchestration_attestation`, `orchestration_crash_recovery_study`, and `/api/operator/live-external-orchestration` expose provider identity, evidence mode, replay windows, idempotency keys, side-effect boundaries, delivery semantics, injected crash/restart studies, resume authority, duplicate-replay suppression, and operator recovery controls while preserving the boundary that this is not exactly-once scheduling, crash-proof orchestration, a full distributed workflow engine, production readiness, or full parity.
- [x] Seraph now also has Batch CJ production SLA orchestration receipts on top of the recorded-live external-orchestration proof: `production_sla_orchestration`, `exactly_once_recovery_evidence`, `duplicate_side_effect_audit`, and `/api/operator/production-sla-orchestration` expose provider windows, jitter budgets, replay windows, failure-injection methods, idempotency scopes, side-effect boundaries, duplicate suppression, reconciliation, operator recovery controls, final-audit linkage, and aggregate benchmark-proof visibility while preserving the boundary that this is not unconditional exactly-once scheduling, crash-proof orchestration, a full distributed workflow engine, production readiness, or full parity.
- [x] Seraph now also has Batch CS continuous orchestration SLO receipts on top of the Batch CJ SLA/effectively-once proof: `continuous_orchestration_slo_monitor`, `crash_failover_soak_v1`, `side_effect_reconciliation_v2`, and `/api/operator/continuous-orchestration-slo` expose a deterministic runtime ledger for monitor, failover, and side-effect reconciliation observations, rolling monitor windows, scheduler/provider health, retry and jitter budgets, crash/failover events, replay authority, idempotency keys, duplicate suppression, irreversible side-effect boundaries, manual recovery state, operator controls, blocked claims, and aggregate benchmark-proof visibility while preserving the boundary that this is not unconditional exactly-once scheduling, crash-proof orchestration, a full distributed workflow engine, production readiness, or full parity.
- [x] Seraph now also has Batch CD production-isolation and security-incident receipts on top of the secure-host hardening proof: `production_isolation_hardening_v2`, `privileged_path_red_team_gauntlet_v2`, `security_incident_recovery_drill`, and `/api/operator/production-isolation-hardening` expose worker-root, browser-profile, connector-credential, extension-quarantine, workflow trust-guard, privileged-path red-team, incident recovery, credential-rotation, operator-notification, operator-control, blocked-claim, and aggregate benchmark-proof visibility while preserving the boundary that this is not secure/private-by-default execution, IronClaw-class security, full host/container/TEE/CVM/Wasm isolation, production readiness, safe autonomous computer use, or full parity.
- [x] Seraph now also has Batch CE live broad reach and production voice/media receipts on top of the Batch BY reach/browser/voice proof: `live_broad_reach_channel_attestation`, `production_voice_media_provider_runtime`, `cross_surface_continuity_recovery`, and `/api/operator/live-reach-media-proof` expose mobile-push and messaging provider identity, evidence mode, consent, pairing, revocation, rate limits, abuse handling, approval handoff, STT/TTS/media-analysis capture boundaries, correction/deletion, provider-failure fallback, cross-surface thread/memory/approval continuity, degraded recovery, blocked claims, and aggregate benchmark-proof visibility while preserving the boundary that this is not broad reach, complete channel coverage, OpenClaw-class reach, voice parity, multimodal parity, production STT/TTS solved, production mobile execution solved, always-available operation, production readiness, or full parity.
- [x] Seraph also retained a historical replay fixture surface: `live_long_horizon_eval_replay_v1` used fixed-time fake-provider fixtures, cross-surface failure taxonomy, and operator-visible receipts across memory, workflow, reach, security, and cockpit surfaces (not live human-outcome superiority or production provider attestation; eval harness retired under `#1521`).
- [x] Seraph now also has an explicit trust-boundary benchmark surface: a named `trust_boundary_and_safety_receipts` suite proves secret-egress containment, delegation/background partitioning, workflow replay drift blocking, and operator-visible safety receipts instead of leaving trust hardening spread across isolated approval and runtime APIs.
- [x] Seraph now also has Batch BO secure capability-host proof: `secure_capability_host` covers host-isolation strategy, browser cookie/session partition strategy, workspace escape blocking, hostile-provider replay blocking, a capability/trust regression matrix, and receipt-surface completeness while preserving the claim boundary that this is deterministic choke-point proof, not full production container or browser credential isolation.
- [x] Seraph now also has an explicit computer-use benchmark surface: the named `computer_use_browser_desktop` suite plus the operator computer-use benchmark surface prove replayable browser task receipts, desktop notification action replay, shared browser/native continuity, and operator-visible computer-use failure taxonomy instead of leaving browser/desktop execution proof at the catalog-summary seam.
- [x] Seraph now also has anticipatory workflow repair and backup-branch supervision: the operator API and cockpit surface pre-repair drafts, backup-branch candidates, condensation-fidelity state, and queue-level anticipatory risk summaries for long-running workflow threads instead of only showing post-failure recovery density.
- [x] Seraph now also has synthesized cross-surface recovery state: observer continuity groups pending follow-through by thread, summarizes degraded reach and pending recovery in one payload, and drives cockpit presence plus desktop-shell recovery actions instead of leaving those surfaces to infer state from raw notifications, queued items, and route rows.
- [x] Seraph now also carries imported capability-family attention and typed source-adapter degradation through that same observer continuity path, so broader reach problems show up in cockpit presence, desktop-shell recovery, and active triage instead of hiding in separate operator inventories.
- [x] The same broader reach continuity contract now also feeds the threaded operator timeline and Activity Ledger, so typed source-adapter and imported-reach recovery remains visible outside the raw observer endpoint and cockpit shell.
- [x] The same broader reach continuity contract now also carries explicit presence-surface inventory across messaging connectors, channel adapters, node adapters, and observer definitions, with ready-versus-attention summaries plus repair/follow-up actions visible in cockpit triage, the desktop shell, the threaded operator timeline, and the Activity Ledger.
- [x] That same broader reach continuity contract now also carries inventory-backed browser-provider and node-adapter surfaces with selected-versus-fallback state plus daemon/network prerequisites, so packaged browser reach and companion/device recovery no longer disappear behind separate operator inventories.
- [x] Seraph now also has a one-channel reach canary: native notifications are the selected canary channel, with deterministic receipts for pairing, revocation, health, bounded retry/fallback, same-thread continuity, memory/context continuity, approval handoff, audit trail, degraded-state UI, and explicit no-sprawl boundaries for Slack, Discord, Telegram, mobile, voice, and other future channels.
- [x] Backend CI now also weights historically slow backend suites, runs ten isolated backend shards in GitHub Actions, and pins the real shard-runner executable contract instead of letting runner skew and stale local assumptions dominate the current backend matrix.
- [x] Runtime routing now also exposes richer provider-planning comparison details, including capability-gap penalties, live-feedback penalties, retained-primary-versus-planning-winner summaries, best-alternate route margins, and the same comparison contract across runtime audit, operator, and activity surfaces.
- [x] Runtime status retains the legacy route-aware `effective_runtime` metadata for compatibility, including wrapper/backend/queue endpoints and active profile.
- [x] Model-fabric runtime and settings truth distinguish configured profiles,
  selected and attempted routes, last actual success, runtime-path-specific
  text/VLM topology, fallback, degradation, receipt persistence, and capability
  proof. The active OpenRouter phase reports configuration-required or degraded
  state when a key, consent, budget, or capability proof is absent; a configured
  key or model is not a live-route receipt.
- [x] Model-fabric interactive REST/WebSocket ingress is deliberately
  fail-closed with zero transport when no authenticated principal is bound. The
  fabric does not synthesize identity to make chat appear functional.
- [x] The production compose and managed local launcher keep the authenticated
  core and canonical workspace independent of CUDA, model weights, local model
  servers, and the VLM wrapper. The offline preflight reports core/auth/
  workspace state separately from OpenRouter configuration and does not claim
  live provider or host proof.
- [x] The extension platform now also exposes package version lines, compatibility truth, publisher metadata, and diagnostics summaries consistently across lifecycle, catalog, and capability surfaces, while the cockpit operator surface summarizes extension health plus update/studio actions instead of leaving package triage buried in separate inventories.
- [x] M9 governed ecosystem foundations now have deterministic local proof: `m9_governed_ecosystem` plus `/api/operator/m9-governed-ecosystem-benchmark` cover manifest governance, lifecycle review gates, managed-connector degradation truth, marketplace governance flow, diagnostics/update triage, benchmark-proof posture, and the claim boundary that this is not competitor superiority or production marketplace security proof.
- [x] Backend CI now also applies per-file watchdog timeouts for the heaviest backend suites, so hung `test_workflows.py` or `test_eval_harness.py` files stop consuming an entire shard budget on hosted runners.
- [x] The additive memory-provider surface now also exposes a provider-neutral adapter model with per-capability sync-policy contracts, a machine-readable canonical-memory contract, explicit provenance taxonomy, guardian-visible provider provenance lines, ranked usefulness diagnostics, stale-versus-irrelevant suppression counts, query-matched canonical project hints that can selectively activate provider-backed user-model augmentation when live recent-project state is sparse, explicit canonical-memory reconciliation diagnostics through the memory API and guardian state, and post-canonical writeback guardrails that suppress duplicate, low-quality, or project-anchorless project-scoped canonical memories before they are mirrored into external providers.
- [x] The benchmark-proof and memory APIs now also expose that same guardian-memory quality contract directly: contradiction-aware recall diagnostics, selective-forgetting policy, reconciliation failure reports, and CI-gated memory benchmark posture are operator-visible instead of implicit.
- [x] M6 memory superiority now has a dedicated deterministic benchmark suite and operator report for long-horizon recall, contradiction handling, stale-memory override, source trust/privacy boundaries, provider-quality diagnostics, and behavior-change receipts.
- [x] Memory providers now also have a deterministic quality gate: provider manifests expose quality declarations, provider hits need evidence IDs plus confidence/provenance/privacy/freshness/conflict/suppression metadata before entering guardian context, noisy/stale/private/credential/authority-drifting evidence is suppressed with receipts, provider-returned secret echoes are redacted, and `/api/operator/memory-provider-quality-gate` exposes the claim-bounded proof.
- [x] Onboarding can now inspect an explicitly user-linked webpage during the current onboarding turn, so Seraph can derive profile or workspace context from a real source without widening onboarding into general browsing.
- [x] The workspace window system now uses flatter terminal-style chrome with close controls, a Windows visibility menu, and per-pane hide/show state instead of only static rounded dashboard cards.
- [x] The capability import program is now complete through all five waves, including Hermes-style runtime primitives, packaged reach surfaces, selective OpenClaw imports, operator-surface visibility, and deterministic proof for the imported capability families.
- [x] The former agent-parity strategy artifact is preserved as closed historical #475 context, not as the accepted target.
- [x] The aggregate agent-parity proof train landed on `develop` through merged PR [#473](https://github.com/seraph-quest/seraph/pull/473), completing deterministic proof-floor coverage for replay, cockpit efficiency, memory-provider quality, workflow endurance, durable workflow state v1, one reach canary, guardian arbitration, governed capability-pack hardening, and guardian-safe multimodal/voice.
- [x] The named parity proof floors are reached as deterministic receipts, not as broad production parity or superiority claims.
- [x] Closed parent [#475](https://github.com/seraph-quest/seraph/issues/475) and its linked batch history preserve the former parity execution program; they are not active roadmap authority.
- [x] The production-grade parity train now has a named readiness proof gate: `production_parity_readiness` plus `/api/operator/production-parity-readiness` expose batch proof paths, Project-field contract requirements, duplicate-scope guardrails, negative-case requirements, receipt-schema fields, current-source gating for competitor-dependent claims, validation classes, and blocked claim boundaries before later batches claim implementation readiness.
- [x] Batch BW now adds a named secure-host hardening proof gate: `production_secure_host_hardening`, `secure_capability_host_live_isolation_v2`, and `/api/operator/secure-capability-host-hardening` expose privileged-path receipt schema, secret replay and redaction checks, browser recovery partitioning, private-network egress denial, extension revocation cutoff, workflow/provider replay trust-drift receipts, blocked claims, and recovery actions. This remains hardening proof, not secure/private-by-default, production-ready, IronClaw-class secure execution, or full parity wording.
- [x] Batch BX now adds named durable-orchestration v2 receipts: `production_durable_orchestration`, `durable_workflow_engine_v2`, and `/api/operator/durable-workflow-engine-v2` expose lease ownership, idempotent transitions, trigger dedupe, unsafe-resume blocking, delegated-artifact adoption gates, blocked claims, and recovery actions. This remains production-oriented orchestration proof, not LangGraph-class durability, exactly-once scheduling, crash-proof orchestration, or solved workflow parity.
- [x] Batch BY now adds named production reach/browser/voice receipts: `production_reach_channel_hardening`, `browser_computer_use_reliability_v2`, `guardian_safe_voice_media_runtime`, and `/api/operator/production-reach-browser-voice` expose paired external messaging identity, revocation, approval handoff, privacy redaction, degraded recovery, browser provider truth, session partitioning, crash recovery, page-drift replay blocking, and guarded voice/media correction/deletion/revocation paths. This remains deterministic hardening proof, not broad reach, complete channel coverage, voice parity, multimodal parity, safe browser automation, or full browser parity.
- [x] Batch BZ now adds named live guardian-learning and memory-provider outcome receipts: `live_guardian_learning_quality`, `guardian_intervention_outcome_cohorts`, `memory_provider_ecosystem_maturity_v1`, `canonical_memory_reconciliation_v2`, `provider_usefulness_regression`, and `/api/operator/live-guardian-learning-quality` expose typed accepted/ignored/corrected/deferred/harmful/helpful/channel-shifted/follow-through outcome cohorts, false-positive and false-negative learning receipts, stale-evidence decay, provider usefulness/degradation/quarantine receipts, canonical-memory precedence, advisory writeback, deletion/export receipts, and provider usefulness regressions. This remains deterministic outcome and provider-maturity proof, not guardian intelligence superiority, solved long-term learning, memory superiority, memory-provider parity, or live human-outcome superiority.
- [x] Batch CA now adds named marketplace lifecycle maturity receipts: `marketplace_grade_capability_lifecycle`, `governed_capability_lifecycle_v2`, `capability_rollback_failure_diagnostics`, and `/api/operator/marketplace-lifecycle-maturity` expose install/update/downgrade/disable/rollback/review/quarantine/diagnostics/staged-rollout receipts, permission and risk deltas, cross-family lifecycle coverage, failed-update recovery, quarantine re-entry, package-count claim blocking, and aggregate benchmark-proof visibility. This remains deterministic lifecycle proof, not production marketplace security, third-party package security proof, ecosystem superiority, package-count superiority, or full marketplace parity.
- [x] Batch CB now adds named production operator-control and parity-train verification receipts: `production_operator_control_parity`, `production_parity_train`, and `/api/operator/production-operator-control-parity` expose long-work control receipts across durable orchestration, secure-host hardening, reach/browser/voice recovery, learning and memory explanations, marketplace lifecycle events, approvals, audit, prior production-train PRs, residual risks, board receipts, and final critic/audit requirements. This remains deterministic operator-control/train proof, not full parity, best cockpit, solved operator control, production readiness, or exceeded-reference-system wording.
- [x] Batch CC now adds named recorded-live external-orchestration and crash-study receipts: `live_external_orchestration_attestation`, `orchestration_crash_recovery_study`, and `/api/operator/live-external-orchestration` expose external scheduler/provider identity receipts, idempotency and side-effect boundaries, replay suppression, injected crash/restart drills, resume authority, recovery controls, blocked claims, and aggregate benchmark-proof visibility. This remains bounded recorded-live and deterministic proof, not exactly-once production scheduling, crash-proof orchestration, a full distributed workflow engine, production readiness, or full parity.
- [x] Batch CD now adds named production-isolation and security-incident receipts: `production_isolation_hardening_v2`, `privileged_path_red_team_gauntlet_v2`, `security_incident_recovery_drill`, and `/api/operator/production-isolation-hardening` expose deterministic and recorded-live proof for worker roots, browser profile partitioning, credential proxy boundaries, extension quarantine, workflow trust guards, privileged-path red-team blocks, incident recovery, credential rotation, operator notification, and blocked claims. This remains bounded proof, not full host/container/TEE/CVM/Wasm isolation, secure/private-by-default execution, production security solved, IronClaw-class secure execution, safe autonomous computer use, production readiness, or full parity.
- [x] Batch CE now adds named live broad reach and production voice/media receipts: `live_broad_reach_channel_attestation`, `production_voice_media_provider_runtime`, `cross_surface_continuity_recovery`, and `/api/operator/live-reach-media-proof` expose live/recorded-live proof for mobile push, external messaging, STT, TTS, media analysis, consent, pairing, revocation, rate limits, abuse handling, approval handoff, provider failure, correction/deletion, cross-surface thread/memory/approval continuity, degraded recovery, and blocked claims. This remains bounded proof, not broad reach, complete channel coverage, OpenClaw-class reach, voice parity, multimodal parity, production STT/TTS solved, production mobile execution solved, always-available operation, production readiness, or full parity.
- [x] Batch CF now adds named recorded-live human-outcome and causal guardian-learning receipts: `live_human_outcome_quality_study`, `guardian_learning_causal_attribution`, `memory_provider_live_regression_monitor`, and `/api/operator/live-human-outcome-learning-proof` expose consent-aware anonymized outcome cohorts, correction/harm/follow-through receipts, residual bias and coverage limitations, counterfactual causal attribution, reversible learning changes, stale-evidence decay, provider usefulness deltas, privacy regression monitoring, quarantine, and blocked claims. This remains bounded proof, not guardian intelligence superiority, solved live learning, live human-outcome superiority, memory superiority, memory-provider parity, production readiness, or full parity.
- [x] Batch CG now adds named recorded-live third-party marketplace attestation and operations receipts: `third_party_marketplace_attestation`, `marketplace_operations_incident_drill`, `publisher_review_and_package_trust`, and `/api/operator/live-marketplace-attestation-proof` expose package provenance, signatures, publisher verification, compatibility, dependency and vulnerability attestation, install/update/downgrade/rollback/quarantine/re-entry operations, failed-update diagnostics, publisher review freshness, trust explanations, package-count claim blocking, and aggregate benchmark-proof visibility. This remains bounded proof, not production-secure marketplace, third-party package security solved, ecosystem superiority, package-count superiority, full marketplace parity, production readiness, or full parity.
- [x] Batch CH now adds named browser-provider attestation and multi-operator usability receipts: `managed_browser_provider_attestation`, `live_multi_operator_usability_study`, `browser_computer_use_recovery_drill`, and `/api/operator/browser-provider-usability-proof` expose local/managed/remote browser provider identity, evidence mode, session partitioning, credential boundaries, download/upload boundaries, provider degradation, recorded-live multi-operator inspect/recover/approval/handoff/audit/keyboard/accessibility/error-rate metrics, fail-closed provider crash/page drift/credential/download-upload recovery, blocked claims, and aggregate benchmark-proof visibility. This remains bounded proof, not safe browser automation, full browser parity, best cockpit, solved operator control, production readiness, or full parity.
- [x] Batch CI now adds named final source-backed parity readiness receipts: `final_source_backed_parity_audit`, `final_claim_ledger_reconciliation`, `operator_final_parity_readiness_report`, and `/api/operator/final-parity-readiness-report` expose current Hermes/OpenClaw/IronClaw source receipts, pressure-axis mapping, production-train issue/PR/Project reconciliation, claim-ledger wording gates, residual gaps, accepted Critic/Contrarian findings, and no-false-completion proof. This remains a final audit gate, not full parity, reference-system exceedance, production readiness, secure/private-by-default, IronClaw-class security, OpenClaw-class reach, safe browser automation, full browser parity, or production-secure marketplace wording.
- [x] Batch CJ now adds named production SLA orchestration and scoped recovery receipts: `production_sla_orchestration`, `exactly_once_recovery_evidence`, `duplicate_side_effect_audit`, and `/api/operator/production-sla-orchestration` expose provider windows, jitter budgets, replay windows, failure-injection methods, idempotency scopes, side-effect boundaries, duplicate suppression, reconciliation, operator recovery controls, final-audit linkage, blocked claims, and aggregate benchmark-proof visibility. This remains bounded SLA/effectively-once proof, not unconditional exactly-once scheduling, crash-proof orchestration, a full distributed workflow engine, production readiness, or full parity.
- [x] Batch CS now adds named continuous orchestration SLO and recovery-operations receipts: `continuous_orchestration_slo_monitor`, `crash_failover_soak_v1`, `side_effect_reconciliation_v2`, and `/api/operator/continuous-orchestration-slo` expose deterministic runtime observation state, rolling monitor windows, scheduler/provider health, retries, jitter budgets, crash/failover soak drills, replay authority, idempotency keys, duplicate suppression, irreversible side-effect boundaries, manual recovery state, operator controls, blocked claims, and aggregate benchmark-proof visibility. This remains bounded continuous-operations proof, not unconditional exactly-once scheduling, crash-proof orchestration, a full distributed workflow engine, production readiness, or full parity.
- [x] Batch CK now adds named independent secure-host review and isolation-hardening receipts: `independent_secure_host_review`, `live_hostile_isolation_drills`, `secure_host_recovery_authority`, and `/api/operator/independent-secure-host-review` expose reviewer scope, finding remediation, hostile prompt/SSRF/filesystem/credential/extension/replay/browser drills, isolation evidence matrices, recovery authority, blocked claims, and aggregate benchmark-proof visibility. This remains bounded security proof, not secure/private-by-default execution, production security solved, IronClaw-class secure execution, hardware-backed/container-grade isolation implementation, production readiness, or full parity.
- [x] Batch CT now adds named container-grade secure-host validation receipts: `container_grade_capability_isolation`, `external_security_validation_v1`, `secret_egress_certification_drill`, and `/api/operator/container-grade-secure-host` expose capability-class isolation decision records, signed tool roots, credential broker and network-boundary checks, external review scope, finding remediation or waiver records, secret-egress certification drills, recovery authority, unsupported hardware-backed/runtime-isolation boundaries, blocked claims, and aggregate benchmark-proof visibility. This remains bounded validation proof, not secure/private-by-default execution, production security solved, IronClaw-class secure execution, hardware-backed/TEE/CVM/Wasm/container isolation implementation, production readiness, or full parity.
- [x] Batch CL now adds named broad-channel SLA, production voice/media quality-gate, and mobile-execution continuity receipts: `broad_channel_sla_operations`, `production_voice_media_quality_gates`, `mobile_execution_continuity`, and `/api/operator/production-reach-voice-mobile` expose provider-window behavior, rate-limit and abuse handling, degraded delivery recovery, coverage-gap claim boundaries, STT/TTS/media quality and latency gates, correction/deletion privacy boundaries, provider-regression fallback, notification approval handoff, mobile action continuity, thread/memory recovery, offline recovery, revocation fail-closed behavior, blocked claims, and aggregate benchmark-proof visibility. This remains bounded reach/voice/mobile proof, not OpenClaw-class reach, voice parity, multimodal parity, always-available operation, production readiness, or full parity.
- [x] Batch CU now adds named broad-reach field-operation, voice/media quality-operation, and bounded reach-SLO receipts: `broad_reach_field_operations`, `voice_media_quality_operations`, `always_available_reach_slo`, and `/api/operator/broad-reach-field-ops` expose provider/channel field matrices, consent and revocation fail-closed checks, rate-limit and abuse drills, degraded recovery, cross-surface continuity IDs, metadata-only redacted receipt boundaries, voice/media quality and latency gates, correction/deletion/privacy controls, offline/provider-failure recovery, coverage gaps, blocked claims, and aggregate benchmark-proof visibility. This remains bounded field-operations proof, not OpenClaw-class reach, complete channel coverage, voice parity, multimodal parity, always-available operation, production readiness, or full parity.
- [x] Batch CM now adds named independent guardian-learning outcome and memory-provider parity-matrix receipts: `independent_outcome_cohort_review`, `task_scoped_causal_learning`, `memory_provider_parity_matrix`, and `/api/operator/independent-learning-memory-parity` expose independent evaluator metadata, sample and power rationale, consent/anonymization, adverse-event review, bounded outcome claims, task-scoped counterfactual causal receipts, confounder boundaries, rollback authority, canonical/advisory memory-provider comparison, provider privacy-regression quarantine, delete/export receipts, blocked claims, and aggregate benchmark-proof visibility. This remains bounded independent learning and memory-provider matrix proof, not guardian intelligence superiority, solved live learning, live human-outcome superiority, memory superiority, full memory-provider parity, production readiness, or full parity.
- [x] Batch CV now adds named bounded longitudinal guardian-learning and memory-provider outcome-operations receipts: `longitudinal_guardian_outcome_study`, `named_baseline_memory_comparison`, `learning_safety_monitor_v2`, and `/api/operator/longitudinal-guardian-outcomes` expose 60-plus day outcome windows, task families, named baseline source/version/limitations, pressure-only baseline comparison, independent evaluator protocol, consent/withdrawal/anonymization, adverse-event review, reversible learning-policy deltas, rollback authority, canonical/advisory provider comparison, stale-behavior blocking, privacy-regression quarantine, delete/export propagation, provider reinstatement review, safe redacted receipts, blocked claims, and aggregate benchmark-proof visibility. This remains bounded longitudinal operations proof, not guardian intelligence superiority, solved live learning, solved long-term learning, live human-outcome superiority, memory superiority, full memory-provider parity, named baseline wins, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch CN now adds named dense long-work operator debugging and recovery-control receipts: `long_work_debugging_recovery`, `operator_control_density`, `independent_operator_usability_accessibility`, and `/api/operator/dense-operator-recovery-control` expose failed-workflow diagnosis, branch/output comparison, interruption resume, cross-batch residual-risk inspection, pause/resume/retry/repair/branch/compare/revoke/quarantine/handoff/rollback/audit controls, task-relative operator-effort receipts, independent usability/accessibility evidence, keyboard-only paths, recovery correctness checks, blocked claims, and aggregate benchmark-proof visibility. This remains bounded operator-control proof, not best/world-class cockpit, solved operator control, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch CW now adds named dense operator mission-control population receipts: `operator_control_population_study`, `named_baseline_cockpit_comparison`, `long_work_debugging_slo`, and `/api/operator/operator-control-population-study` expose population-study metrics, pressure-only named cockpit baselines, searchable timeline/log-diff/replay/runbook/handoff surfaces, long-work debugging SLOs, redacted safe receipt handles, receiver scope-renewal handoff, read-only replay/runbook boundaries, blocked claims, and aggregate benchmark-proof visibility. This remains bounded mission-control proof, not best/world-class cockpit, solved operator control, approval-transfer, tamper-proof audit, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch CO now adds named bounded production marketplace-security and package-network receipts: `independent_package_security_review`, `hostile_ecosystem_package_drills`, `package_network_incident_operations`, `publisher_trust_vulnerability_handling`, `marketplace_rollback_quarantine_diagnostics`, and `/api/operator/production-marketplace-security` expose reviewer independence, package digest/signature/key trust, SBOM/dependency graph digests, vulnerability source/database freshness, severity/remediation/waiver policy, hostile package fail-closed drills, private-network/SSRF/secret/workspace denial decisions, rollback snapshots, quarantine/re-entry state, operator notification, raw receipt paths, blocked claims, and aggregate benchmark-proof visibility. This remains bounded marketplace-security proof, not production-secure marketplace, solved third-party package security, ecosystem superiority, full marketplace parity, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch CX now adds named marketplace registry-corpus and continuous security-operation receipts: `marketplace_security_corpus_v1`, `continuous_vulnerability_monitoring`, `publisher_trust_operations`, and `/api/operator/marketplace-security-corpus` expose package families, provenance, signatures, publisher keys, SBOM/dependency graphs, compatibility, review state, scanner-source freshness, waiver expiry, remediation SLA, critical/high denial decisions, install/update/downgrade/rollback/quarantine/re-entry diagnostics, package-network/secret/workspace denial receipts, redacted safe handles, blocked claims, and aggregate benchmark-proof visibility. This remains bounded corpus/operation proof, not a production-secure marketplace, solved third-party package security, ecosystem superiority, package-count superiority, full marketplace parity, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch CP now adds named bounded redacted browser/computer-use safety receipt evidence: `live_browser_task_depth`, `autonomous_browser_safety_controls`, `browser_session_partitioning_security`, `site_specific_recovery_drills`, `browser_provider_reliability_matrix`, `independent_browser_usability_review`, and `/api/operator/safe-autonomous-browser-computer-use` expose safe-target task-depth receipt evidence, approval-scoped browser action controls, dangerous-action default blocks, session/profile/cookie/credential/download/upload/network boundaries, site-specific recovery, provider reliability, independent usability summaries, redacted receipt evidence-body digests, blocked claims, and aggregate benchmark-proof visibility. This remains bounded browser proof, not blanket safe browser automation, safe autonomous computer use, full browser parity, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch CY now adds named managed browser/computer-use production-depth receipts: `browser_task_breadth_matrix`, `browser_auth_partition_operations`, `site_drift_recovery_slo`, and `/api/operator/browser-computer-use-parity-depth` expose safe-target task breadth, provider identity, reliability windows, auth/session partition operations, profile/cookie/credential/download/upload/filesystem/network boundaries, dangerous-action blocking, site-drift recovery SLOs, prior CP safety-boundary linkage, blocked claims, and aggregate benchmark-proof visibility. This remains bounded browser-depth proof, not blanket safe browser automation, safe autonomous computer use, full browser parity, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch DG now adds bounded browser/computer-use parity evidence receipts: `safe_autonomous_browser_runtime_v1`, `full_browser_parity_matrix_v1`, `real_site_drift_recovery_v2`, `browser_session_partition_certification_v1`, and `/api/operator/full-browser-parity` expose safe-target runtime task evidence, provider execution caveats, blocked existing-session attachment, profile/cookie/credential/download/upload/filesystem/clipboard/network/private-data boundary matrices, deterministic safe-target drift fixture recovery v2, hostile-browser negative cases, partition certification-scope receipts, redacted safe receipts, blocked claims, and aggregate benchmark-proof visibility. This remains bounded evidence, not blanket safe browser automation, safe autonomous computer use, full browser parity, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch CQ is closed by merged PR [#521](https://github.com/seraph-quest/seraph/pull/521), and `/api/operator/final-parity-readiness-report` now treats [#512](https://github.com/seraph-quest/seraph/issues/512) as Done with PR Merged and Code Review Passed. The exact bounded wording now allowed is: "Seraph has completed a board-backed parity proof train and final claim-lift audit with bounded receipts."
- [x] Batch DA now adds bounded production workflow-guarantees receipts: `production_workflow_state_machine_v1`, `crash_proof_orchestration_fault_campaign`, `external_side_effect_reconciliation_v3`, and `/api/operator/production-workflow-guarantees` expose DA-specific persisted authority state, workflow leases, worker ownership, replay windows, recovery authority, declared fault-campaign coverage, side-effect reconciliation v3, missing-live-evidence reporting, blocked claims, and aggregate benchmark-proof visibility. This remains bounded workflow-guarantees proof, not unconditional exactly-once scheduling, crash-proof orchestration, solved durable workflows, full distributed workflow parity, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch DB now adds bounded certified secure-host covered-path receipts: `runtime_isolation_implementation_v1`, `credential_broker_egress_enforcement_v1`, `external_security_certification_v1`, `hostile_runtime_escape_gauntlet_v1`, and `/api/operator/certified-secure-host` expose covered-path capability policy hooks, runtime isolation profiles, tool/field/destination-scoped secret refs, endpoint/private-network/DNS/revocation denial receipts, MCP site-policy endpoint blocking, process-runtime network-client marker denial, external review/certification-scope records, finding retest and waiver expiry, hostile prompt/SSRF/DNS/filesystem/cookie/package/credential/replay drills, hardware-backed substitute boundaries, blocked claims, and aggregate benchmark-proof visibility. This remains bounded covered-path enforcement/review proof, not secure/private-by-default execution, production security solved, IronClaw-class secure execution, hardware-backed/TEE/CVM/Wasm/container isolation, formal security certification, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch DC now adds bounded selected-channel reach/media campaign receipts: `always_available_reach_operations_v1`, `voice_media_parity_runtime_v1`, `mobile_cross_surface_continuity_v1`, `reach_degraded_recovery_field_campaign`, and `/api/operator/always-available-reach-media` expose selected mobile/messaging/native/browser/web campaign windows, pairing/revocation, rate-limit and abuse recovery, 14-day equivalent degraded-recovery metrics, STT/TTS/voice/media quality and latency receipts, correction/deletion/privacy controls, provider-regression fallback, cross-surface continuity, false/missed delivery metrics, operator repair, redacted receipts, blocked claims, and aggregate benchmark-proof visibility. This remains bounded campaign proof, not OpenClaw-class reach, complete channel coverage, always-available operation, voice/media parity, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch DD now adds bounded generalized guardian-outcome and memory-provider parity receipts: `generalized_guardian_outcome_study_v1`, `full_memory_provider_parity_matrix_v1`, `causal_learning_outcome_thresholds_v1`, `memory_baseline_comparison_v1`, and `/api/operator/generalized-guardian-outcomes` expose predeclared multi-decision outcome protocols, independent evaluator metadata, consent/withdrawal/anonymization, fairness and adverse-event review, expanded provider dimension matrices, causal threshold gates, current-source-limited pressure baselines, redacted receipts, blocked claims, and aggregate benchmark-proof visibility. This remains bounded generalized outcome/provider-matrix proof, not guardian intelligence superiority, solved live learning, solved long-term learning, live-human-outcome superiority, memory superiority, full memory-provider parity, named baseline wins, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch DE now adds bounded operator-control certification receipts: `operator_control_certification_v1`, `mission_control_population_study_v2`, `long_work_recovery_slo_v2`, `operator_error_detectability_v1`, and `/api/operator/operator-control-certification` expose full required-control coverage, click/keystroke/latency/recovery/effort telemetry, accessibility and keyboard-only paths, stale approval blocking, safe denial, confidence calibration, recovery correctness, pressure-only named baselines, redacted tamper-evident receipts, blocked claims, and aggregate benchmark-proof visibility. This remains bounded operator-control proof, not formal certification, best/world-class cockpit, solved operator control, approval-transfer solved, tamper-proof audit, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch DF now adds bounded marketplace and third-party package-security evidence receipts: `production_secure_marketplace_v1`, `third_party_package_security_certification_v1`, `marketplace_live_corpus_operations_v2`, `hostile_package_lifecycle_gauntlet_v1`, and `/api/operator/production-secure-marketplace` expose larger live-corpus provenance, signatures, publisher verification, SBOM/dependency evidence, scanner freshness, waiver/remediation policy, fail-closed lifecycle operations, hostile package drills, external review/certification-scope records, redacted safe receipts, blocked claims, and aggregate benchmark-proof visibility. This remains bounded marketplace/package-security proof, not production-secure marketplace, solved third-party package security, formal package-security certification, ecosystem superiority, package-count superiority, full marketplace parity, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch DH now adds bounded final production-parity reconciliation receipts: `production_readiness_soak_v1`, `final_full_parity_claim_lift_v1`, `reference_system_source_refresh_v3`, `false_completion_scan_v3`, `board_pr_issue_reconciliation_v3`, and `/api/operator/final-production-parity` expose DA-DG issue/PR/board reconciliation, June 11, 2026 manual Hermes/OpenClaw/IronClaw source-review receipts, seven-area soak-readiness reconciliation, SCL-043 through SCL-050 claim-lift decisions, stale PR closure evidence, false-completion scan receipts, and Critic/Contrarian dispositions. This remains bounded reconciliation proof, not production readiness, full parity, superiority, secure/private-by-default execution, OpenClaw-class reach, IronClaw-class execution, solved operator control, solved learning, or exceeded-reference-system wording.
- [x] Batch DI now adds bounded production orchestration hard-guarantee evidence receipts: `production_orchestration_hard_guarantees_v1`, `distributed_workflow_recovery_operations_v1`, `external_side_effect_correctness_v4`, `scheduler_failover_soak_v1`, `orchestration_false_claim_scan_v1`, and `/api/operator/production-orchestration-hard-guarantees` expose durable queue/scheduler leases, worker failover, replay authority, distributed recovery, side-effect correctness v4, accelerated fixture soak receipts with missing-live-window markers, operator recovery controls, false-claim scans, blocked claims, and aggregate benchmark-proof visibility. This remains bounded hard-guarantee evidence, not unconditional exactly-once scheduling, crash-proof orchestration, continuous live-soak completion, solved durable workflows, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch DJ now adds bounded certification-track secure runtime isolation receipts: `production_grade_secure_capability_host_evidence_v1`, `secure_host_cross_surface_attack_chain_v1`, `credential_broker_egress_soak_v1`, `runtime_isolation_attestation_matrix_v1`, `secure_host_operator_recovery_authority_v1`, `secure_host_false_claim_scan_v1`, and `/api/operator/production-grade-secure-capability-host` expose cross-surface hostile chains, credential egress, runtime-attestation matrices, operator recovery authority, safe redacted digests, false-claim scans, blocked claims, and aggregate benchmark-proof visibility. This remains bounded certification-track proof, not secure/private-by-default execution, production security solved, IronClaw-class secure execution, hardware-backed isolation, TEE/CVM/Wasm/container runtime-isolation, formal security certification, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch DK now adds bounded reach/voice production-operations receipts: `always_available_reach_live_ops_v1`, `voice_media_production_parity_candidate_v1`, `channel_incident_response_v1`, `cross_surface_reach_continuity_v2`, `reach_media_false_claim_scan_v1`, and `/api/operator/reach-voice-production-ops` expose selected live/degraded channel windows, provider identity, consent, pairing, revocation, rate-limit and abuse handling, provider outage/fallback drills, offline recovery, false/missed delivery metrics, operator repair actions, STT/TTS/voice/media quality and latency candidates, correction/deletion/privacy controls, cross-surface thread/memory/approval/notification/operator-handoff continuity, safe redacted receipt handles, blocked claims, and aggregate benchmark-proof visibility. This remains bounded operations evidence, not OpenClaw-class reach, complete channel coverage, always-available operation, voice/media parity, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch DS now adds bounded post-DP reach/channel gap-closure receipts: `post_dp_reach_channel_gap_closure_v1`, `selected_reach_surface_readiness_v2`, `channel_degraded_recovery_v2`, `guardian_reach_continuity_v2`, `voice_media_privacy_fallback_v2`, `reach_channel_false_claim_scan_v2`, and `/api/operator/post-dp-reach-channel-gap-closure` expose selected `native_notification` and `websocket` readiness, consent, pairing, revocation, provider health, degraded recovery, operator repair, guardian-aware timing/restraint continuity, thread/memory/approval continuity, voice/media privacy fallback, staged mobile/messaging/voice channel gaps, safe redacted receipt handles, false-claim scan receipts, blocked claims, and aggregate benchmark-proof visibility. This remains bounded gap-closure evidence, not OpenClaw-class reach, complete channel coverage, always-available operation, voice/media parity, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch DL now adds bounded live guardian-memory field-program receipts: `live_long_horizon_guardian_learning_field_study_v1`, `memory_behavior_change_ablation_v1`, `live_memory_provider_parity_operations_v1`, `independent_guardian_outcome_candidate_review_v1`, `longitudinal_learning_safety_monitor_v3`, `guardian_memory_false_claim_scan_v1`, and `/api/operator/live-guardian-memory-field-program` expose pre-registered field windows, consent/withdrawal/anonymization, fixture-vs-live markers, memory-enabled behavior changes against memory-disabled or memory-limited counterfactuals, canonical/advisory/degraded/stale/conflicting/privacy-limited provider operations, delete/export propagation, quarantine, reinstatement, independent review, learning safety negative cases, safe redacted receipt handles, false-claim scan receipts, blocked claims, and aggregate benchmark-proof visibility. This remains bounded field-program evidence, not guardian intelligence superiority, solved learning, live-human-outcome superiority, memory superiority, full memory-provider parity, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch DM now adds bounded operator-control production-certification receipts: `operator_control_certification_v2`, `operator_control_live_population_v1`, `tamper_evident_audit_candidate_v1`, `authority_transfer_recovery_v1`, `operator_control_false_claim_scan_v1`, and `/api/operator/operator-control-production-certification` expose required dense long-work controls, stale-approval blocking, safe denial, recovery correctness, operator takeover, recorded-live plus fixture population telemetry, keyboard/accessibility floors, digest-linked tamper-evident audit candidate receipts, unauthorized mutation denial, authority-transfer scope renewal, replay/runbook boundaries, redacted safe receipt handles, false-claim scan receipts, blocked claims, and aggregate benchmark-proof visibility. This remains bounded production-certification evidence, not solved operator control, best/world-class cockpit, approval-transfer solved, tamper-proof audit, formal certification, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch DN now adds bounded marketplace production-security certification-track receipts: `marketplace_security_certification_track_v1`, `production_secure_marketplace_live_ops_v2`, `ecosystem_supply_chain_operations_v1`, `hostile_package_lifecycle_gauntlet_v2`, `publisher_trust_vulnerability_ops_v1`, `marketplace_false_claim_scan_v1`, and `/api/operator/marketplace-production-security` expose certification-track review scope, finding/retest/waiver expiry, install/update/downgrade/rollback/quarantine/re-entry operations, provenance/signature/publisher-key/SBOM/dependency evidence, scanner freshness, hostile package lifecycle v2 denials, publisher trust and vulnerability operations, redacted safe receipt handles, false-claim scan receipts, blocked claims, and aggregate benchmark-proof visibility. This remains bounded marketplace production-security evidence, not production-secure marketplace, solved third-party package security, formal package-security certification, ecosystem superiority, full marketplace parity, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch DO now adds bounded browser/computer-use production-safety receipts: `browser_computer_use_production_safety_v1`, `safe_browser_automation_live_ops_v1`, `credentialed_site_recovery_v1`, `browser_provider_parity_candidate_v1`, `browser_session_partition_attestation_v2`, `browser_false_claim_scan_v1`, and `/api/operator/browser-computer-use-production` expose provider identity and support states, session/profile/cookie/credential/download/upload/filesystem/clipboard/network/private-data boundaries, hostile-page fail-closed cases, dangerous-action policy, recorded-live safe-target operations, credentialed test-account recovery, provider degradation, existing-session blocks, redacted safe receipts, false-claim scans, blocked claims, and aggregate benchmark-proof visibility. This remains bounded production-safety evidence, not safe browser automation, safe autonomous computer use, OpenClaw-class browser reach, full browser parity, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch DW now adds bounded post-DP browser/computer-use reliability gap-closure receipts: `post_dp_browser_computer_use_reliability_v1`, `browser_live_provider_reliability_v2`, `browser_session_boundary_enforcement_v3`, `browser_credentialed_recovery_v2`, `browser_site_drift_recovery_v3`, `browser_hostile_page_safety_v2`, `browser_provider_degradation_v2`, `browser_computer_use_false_claim_scan_v2`, and `/api/operator/post-dp-browser-computer-use-reliability` expose non-duplicate successor evidence beyond CH/CP/CY/DG/DO/DP, selected provider degradation, no-silent-fallback behavior, recovery-pressure session boundaries, credentialed test-account recovery, site drift, hostile-page fail-closed behavior, artifact provenance, negative proof validators, redacted receipts, blocked claims, and aggregate benchmark-proof visibility. This remains bounded reliability evidence, not safe browser automation, safe autonomous computer use, OpenClaw-class browser reach, full browser parity, arbitrary credentialed browsing safety, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch DX now adds the final bounded post-DQ-DW claim-readiness release-gate receipts: `post_dq_dw_board_pr_issue_reconciliation_v1`, `post_dq_dw_claim_ledger_reconciliation_v1`, `reference_system_source_refresh_v5`, `false_completion_scan_v5`, `post_dq_dw_critic_contrarian_no_block_v1`, and `/api/operator/post-dq-dw-claim-readiness` expose DQ-DX Done/Merged/Passed board receipts, PR #589 merge state, SCL-059 through SCL-066 reconciliation, 2026-06-12 Hermes/OpenClaw/IronClaw stored source-refresh receipts, X article access caveat, false-completion scans, Critic/Contrarian receipts, blocked claims, and aggregate benchmark-proof visibility. This permits only exact bounded release-gate wording, not production readiness, full parity, reference-system exceedance, secure/private-by-default, safe browser automation, full browser parity, solved operator-control, solved learning, production-secure marketplace, or broad superiority wording.
- [x] Batch DY now adds bounded post-DX live durable orchestration parity-proof receipts: `post_dx_live_durable_orchestration_v1`, `recorded_live_orchestration_window_v1`, `crash_restart_failover_drill_v3`, `multi_agent_handoff_durability_v2`, `side_effect_reconciliation_v6`, `operator_recovery_control_v4`, `orchestration_false_claim_scan_v3`, and `/api/operator/post-dx-live-durable-orchestration` expose recorded-live and accelerated orchestration windows, scheduler/provider jitter, crash/restart/failover drills, replay authority, duplicate suppression, side-effect reconciliation, multi-agent handoff durability, operator recovery controls, residual-risk markers, false-claim scans, blocked claims, and aggregate benchmark-proof visibility. This remains bounded parity-proof evidence, not unconditional exactly-once scheduling, crash-proof orchestration, solved durable workflows, LangGraph-class parity, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch DZ now adds bounded post-DX formal secure runtime isolation proof receipts: `post_dx_formal_secure_runtime_isolation_v1`, `runtime_isolation_attestation_evidence_v2`, `credential_broker_egress_enforcement_v3`, `hostile_chain_containment_v4`, `external_security_review_certification_track_v2`, `secure_runtime_recovery_authority_v3`, `secure_runtime_false_claim_scan_v3`, and `/api/operator/post-dx-formal-secure-runtime-isolation` expose runtime-attestation evidence, credential-broker egress enforcement, hostile-chain containment, external review/certification-track records, operator recovery authority, unsupported hardware-backed and TEE/CVM/Wasm/container markers, command-backed false-claim scans, blocked claims, and aggregate benchmark-proof visibility. This remains bounded proof, not secure/private-by-default execution, production security solved, IronClaw-class execution, hardware-backed isolation, TEE/CVM/Wasm/container runtime-isolation, formal certification, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch EA now adds bounded post-DX reach and voice/media parity-proof receipts: `post_dx_reach_voice_media_parity_proof_v1`, `multi_channel_reach_reliability_v3`, `voice_media_quality_latency_v3`, `reach_abuse_recovery_v3`, `cross_surface_reach_continuity_v3`, `reach_voice_media_false_claim_scan_v3`, and `/api/operator/post-dx-reach-voice-media-parity-proof` expose selected and candidate multi-channel reliability, provider identity, consent, pairing, revocation, false/missed delivery metrics, rate limits, abuse handling, degraded/offline recovery, voice/media quality and latency gates, correction/deletion/privacy controls, provider-regression fallback, cross-surface continuity, coverage gaps, safe redacted receipts, false-claim scans, blocked claims, and aggregate benchmark-proof visibility. This remains bounded parity-proof evidence, not OpenClaw-class reach, complete channel coverage, always-available operation, voice/media parity, production mobile execution solved, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch EB now adds bounded guardian learning and memory live controls: `/api/memory/live-controls`, `/api/memory/guardian-memory-live-control`, `/api/operator/memory-live-controls`, `/api/operator/guardian-memory-live-control`, and the cockpit expose learning-impact review, stale-evidence decay, provider quarantine and reinstatement, provider usefulness triage, rollback authority, delete/export propagation visibility, fail-closed privacy-boundary validation, trusted memory-control provenance, and safe provider recovery. This is live operator control over existing guardian-learning and memory-provider operations, not solved learning, guardian intelligence superiority, live-human-outcome superiority, generalized outcome superiority, memory superiority, best-in-class memory, full memory-provider parity, production readiness, full parity, or reference-system exceedance.
- [x] Batch EC now adds bounded live workflow controls: `/api/workflows/runs/{run_identity}/control` exposes pause, resume, cancel, retry, redirect, recover, and replay-aware operator controls with lease, scope, resume-plan, receipt, and audit boundaries. This is live intervention control for existing workflow runs, not solved durable workflows, exactly-once scheduling, crash-proof orchestration, LangGraph-class parity, solved operator-control, production readiness, full parity, or reference-system exceedance.
- [x] Batch ED now adds bounded marketplace lifecycle controls: extension review, quarantine, re-entry, rollback, install, and update surfaces expose lifecycle decision receipts, permission deltas, provenance boundaries, rollback authority, and operator-visible recovery state. This is live ecosystem control for existing governed-extension flows, not production-secure marketplace, solved third-party package security, formal package-security certification, full marketplace parity, ecosystem superiority, production readiness, full parity, or reference-system exceedance.
- [x] Batch EE now adds bounded browser/computer-use live reliability and recovery controls: `/api/browser/sessions`, `/api/browser/sessions/{session_id}/snapshot`, `/api/browser/sessions/{session_id}/control`, `/api/operator/browser-computer-use-control`, and the cockpit expose owner-scoped browser sessions, explicit provider degradation, no-silent-fallback replay acknowledgement, partition revision and reset controls, boundary-decision visibility, redacted artifact provenance, and quarantine/recover/reset/replay/close actions. This remains bounded live control, not safe browser automation, safe autonomous computer use, OpenClaw-class browser reach, full browser parity, arbitrary credentialed browsing safety, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch EG now adds browser workbench and durable session-journal capability: `/api/browser/sessions`, `/api/browser/sessions/{session_id}/snapshot`, `/api/browser/sessions/{session_id}/journal`, `/api/operator/browser-computer-use-control`, and the cockpit can open URL/provider/capture-scoped browser sessions, snapshot existing owner-scoped sessions, show journal receipts, and reload metadata-first session history from `artifacts/browser-session-journal/session-journal.jsonl` without storing raw DOM, screenshots, secrets, credentials, profile paths, or private page content in operator summaries. This remains bounded browser workbench capability, not safe browser automation, safe autonomous browser/computer use, OpenClaw-class browser reach, full browser parity, arbitrary credentialed browsing safety, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch EF now adds the bounded post-DX final parity and exceedance claim-lift gate: `post_dx_final_board_pr_issue_reconciliation_v1`, `post_dx_final_claim_ledger_reconciliation_v1`, `reference_system_source_refresh_v6`, `false_completion_scan_v6`, `post_dx_final_critic_contrarian_no_block_v1`, and `/api/operator/post-dx-final-parity-claim-lift` reconcile DY-EE feature-control batches, issue [#594](https://github.com/seraph-quest/seraph/issues/594), SCL-067 through SCL-072, June 18, 2026 Hermes/OpenClaw/IronClaw source pressure, X article access caveat, false-completion scans, Critic/Contrarian receipts, aggregate benchmark-proof visibility, and blocked claims. This permits only exact SCL-072 bounded final-gate wording, not production readiness, full parity, reference-system exceedance, secure/private-by-default, safe browser automation, full browser parity, solved operator-control, solved learning, production-secure marketplace, or broad superiority wording.
- [x] The closed post-DX stronger-proof/control issues [#590](https://github.com/seraph-quest/seraph/issues/590)-[#597](https://github.com/seraph-quest/seraph/issues/597) historically extended the now-closed parent [#475](https://github.com/seraph-quest/seraph/issues/475). DY, DZ, EA, EB, EC, ED, EE, and EF landed as large PR-sized batches covering live durable orchestration, formal secure runtime isolation, reach/voice-media evidence, guardian learning and memory controls, operator control, marketplace security/lifecycle controls, browser/computer-use controls, and the final claim-lift gate. These records are shipped evidence, not current roadmap or execution anchors; broad full-parity, production-ready, secure/private-by-default, safe-browser, marketplace, operator-control, learning, memory, and superiority wording remains blocked unless claim-ledger rows permit exact wording.
- [x] Batch DP now adds bounded post-DI-DO release-gate receipts: `full_parity_claim_lift_audit_v1`, `production_readiness_reconciliation_v2`, `reference_system_source_refresh_v4`, `post_di_do_board_pr_issue_reconciliation_v1`, `false_completion_scan_v4`, `final_critic_contrarian_no_block_v1`, and `/api/operator/full-parity-release-gate` expose current 2026-06-11 Hermes/OpenClaw/IronClaw pressure-only source receipts, DI-DO issue/PR/Project reconciliation, stale issue-body caveats, seven-area production-readiness reconciliation receipts, exact SCL-051 through SCL-058 claim decisions, false-completion scans, Critic/Contrarian no-block receipts, and aggregate benchmark-proof visibility. This remains a bounded release-gate audit, not production readiness, product-wide full parity, reference-system exceedance, secure/private-by-default, safe autonomous browser/computer-use, solved operator-control, guardian-superiority, memory-superiority, or ecosystem-superiority wording.
- [x] Batch DQ now adds bounded post-DP durable-orchestration gap-closure receipts: `post_dp_durable_orchestration_v1`, `multi_agent_handoff_recovery_v1`, `scheduler_crash_restart_recovery_v1`, `side_effect_reconciliation_v5`, `orchestration_false_claim_scan_v2`, and `/api/operator/post-dp-durable-orchestration` expose persisted recovery packets, restart metadata preservation, lease-guarded recovery authority, multi-agent handoff blocking, trigger record-only semantics, side-effect reconciliation, guardian restraint, safe redacted operator projections, false-claim scans, and aggregate benchmark-proof visibility. Workflow runtime writes now fail closed before tool side effects when required durable state cannot be recorded. This remains bounded orchestration recovery evidence, not exactly-once scheduling, crash-proof orchestration, solved durable workflows, LangGraph-class parity, production readiness, full parity, or exceeded-reference-system wording.
- [x] Batch DR now adds bounded post-DP secure capability-host gap-closure receipts: `post_dp_secure_capability_host_gap_closure_v1`, `runtime_profile_selection_v2`, `deny_default_credential_egress_v2`, `hostile_capability_chain_quarantine_v2`, `secure_host_recovery_authority_v2`, `secure_host_false_claim_scan_v2`, and `/api/operator/post-dp-secure-capability-host` expose explicit runtime profile selection, deny-by-default egress, scoped credential refs, hostile cross-surface quarantine, operator-owned recovery authority, safe redacted receipts, false-claim scans, blocked claims, and aggregate benchmark-proof visibility. This remains bounded gap-closure evidence, not secure/private-by-default execution, production security solved, IronClaw-class secure execution, hardware-backed isolation, TEE/CVM/Wasm/container runtime-isolation, formal security certification, production readiness, full parity, or exceeded-reference-system wording.
- [ ] Full parity and targeted exceedance are not complete; after Batches DQ-EF, every stronger public claim still requires exact claim-ledger permission plus stronger underlying evidence. Full always-available reach and full voice/media parity, generalized outcome superiority and memory superiority, best/world-class cockpit and solved operator-control claims, production-secure marketplace and solved third-party package-security claims, blanket safe browser automation and full browser parity, production readiness, full parity, security superiority, OpenClaw-class reach, exactly-once/crash-proof orchestration, LangGraph-class parity, solved learning, full memory-provider parity, and broad superiority evidence remain blocked except for exact SCL-067/SCL-068/SCL-069/SCL-070/SCL-071/SCL-072 bounded wording.
- [ ] No workstream is complete yet.
- [ ] Seraph is not yet the complete guardian product defined as Planned by the [Project Constitution](./00-project-constitution.md).

## Docs Contract

- [x] the Project Constitution and ADRs solely define the accepted target.
- [x] `docs/research/10-competitive-benchmark.md` owns the comparative judgment.
- [x] `docs/research/11-superiority-program.md` owns the design-level superiority program.
- [x] this file owns the fastest shipped snapshot on `develop`.
- [x] historical roadmap/parity files are non-operational stubs; Git history preserves their detail.
- [x] `docs/implementation/08-docs-contract.md` owns documentation classification and validation rules.
- [x] the GitHub Project, issues, and PRs own active execution and review state.

## Current Focus On `develop`

- [x] The extension-platform transition and five-wave capability import program are now represented in the shipped state on `develop`.
- [x] Seraph now ships Hermes-style runtime primitives (`execute_code`, `delegate_task`, `clarify`, `todo`, `session_search`) plus packaged browser, messaging, automation, node, canvas, and workflow-runtime surfaces through the extension architecture.
- [x] Local Gemma direct chat now stays bounded to true lightweight conversation: bare domains, explicit URLs, and website/tool-intent prompts route through the agent path, and onboarding bare domains normalize to scoped `https://...` browser access instead of being swallowed by no-tools chat.
- [x] The workspace now makes imported capability reach, extension governance, and runtime-path/capability-family spend attribution visible inside the operator surface instead of leaving the new breadth opaque.
- [x] The runtime now exposes provider-neutral source contracts and source inventory for public-web tools, managed authenticated connectors, and raw MCP gaps, so Seraph can compose source-aware routines without hardcoding one provider pipeline per use case.
- [x] The runtime now also exposes reusable source-review planning for daily review, progress review, and goal-alignment review, so source routines can stay connector-first and provider-neutral even when one preferred adapter cannot satisfy every review step.
- [x] The runtime now also exposes executable adapter-backed source actions plus provider-neutral report-publication planning, so authenticated connector workflows can move from evidence gathering into bounded write/report follow-through without inventing provider-specific action paths.
- [x] Authenticated MCP-backed sources now keep their source context through runtime wrappers, so operator metadata, approval context, and workflow checkpoint gating can distinguish generic external MCP from authenticated external-source execution.
- [x] The extension ecosystem now exposes one operator-readable package-health layer across catalog, lifecycle, and cockpit surfaces, including compatibility, diagnostics, governance signals, and direct update-versus-studio follow-through for installed packages.
- [x] The capability and cockpit operator surfaces now also compose starter packs, extension packs, and packaged runbooks into one marketplace-flow layer with readiness counts, blocking reasons, install/update actions, and draft follow-through instead of scattering marketplace composition across separate inventories.
- [x] Guardian memory now exposes a deeper additive memory-provider surface: extension-backed provider inventory, lifecycle-managed provider config/toggle state, capability-state governance, additive retrieval, additive user/project modeling augmentation, stale-provider-evidence suppression, advisory post-canonical provider writeback, and explicit canonical-memory precedence when external providers are configured or unavailable.
- [x] Guardian learning now also explains when live outcomes and procedural guidance disagree, when fresh live evidence is overruling older durable guidance, and when competing project anchors plus negative intervention trends should force conservative judgment.
- [x] The cockpit now exposes denser workflow-operating control through step-focus summaries, direct failed-step context handoff, direct output reuse and output-comparison drafts from workflow family rows, explicit branch-origin and failure-lineage debugging, family-history comparison, best-continuation controls, denser ancestor/peer/failure-lineage follow-through actions, direct family-row checkpoint drill-in, direct family-row retry/repair controls, bundled family next-step planning drafts, richer verified artifact source/family follow-through with unresolved-state fallback, direct artifact source-run open/continue plus source-failure/related-output comparison shortcuts, explicit candidate-source rows for ambiguous lineage, and active-triage workflow quick actions including failure-context reuse, direct best-continuation control, direct recovery controls, and keyboard-first best-continuation/comparison plus artifact next-step/source follow-through instead of leaving those actions buried in the inspector.
- [x] The cockpit now also exposes workspace-level workflow orchestration grouped by thread, with long-running session selection, lead-run step focus, recoverability summaries, and direct open-thread/continue/failure-context or next-step actions instead of tying workflow supervision only to one active session.
- [x] The cockpit desktop shell and presence pane now also surface continuity health, grouped thread follow-through, top recovery actions, and recommended focus across browser/native reach instead of only raw route rows and continuity item lists.
- [x] The cockpit desktop shell, presence pane, and active triage now also surface degraded typed source adapters and imported capability-family attention from the observer continuity contract, so broader reach issues are actionable from the same operator flow as route failures and queued follow-through.
- [x] The cockpit desktop shell, presence pane, and active triage now also surface explicit presence-surface ready/attention summaries plus direct repair/follow-up drafts for messaging, adapter, and observer surfaces, so broader non-browser reach no longer hides behind route-only health or catalog inventory views.
- [x] Runtime Reliability now has deterministic proof for activity-ledger attribution, imported capability surfaces, and simulation-grade route-planning visibility in addition to the earlier guardian/runtime contracts.
- [x] Runtime Reliability now rate-limits repeated browser and sandbox timeout audit receipts, preserving a grouped degraded provider signal without flooding operator/status surfaces during local chat or VLM backlog work.
- [x] **Historical develop baseline:** Runtime Reliability kept cockpit and settings metadata refreshes fast by separating configured/effective VLM runtime metadata from live GPU route probes; the accepted #775 phase replaces that readiness contract with governed OpenRouter status and explicit blocked/degraded receipts.
- [x] **Historical develop baseline:** Settings opened and reopened on the Screenshot/VLM section without eager-loading unrelated panels; the accepted #775 phase retains the bounded operator surface while removing local VLM inference as an active dependency.
- [x] **Historical develop baseline:** Runtime Reliability kept health, session, and artifact-storage status responsive while screenshot/VLM backlog metadata was slow; the accepted #775 phase preserves bounded metadata and reports OpenRouter policy/admission state instead of requiring GPU/VLM readiness.
- [x] The Project Constitution owns accepted direction; active execution is tracked in the GitHub Project, issues, and PRs, while the historical roadmap points to Git history.
- [x] The cross-cutting world-class strategy translation is tracked in `docs/implementation/11-world-class-strategy-delivery.md`.
- [x] The board-backed full-completion train has completed bounded CJ-CQ implementation and audit receipts, and PR #521 permits only the exact bounded proof-train wording. This does not ship broad parity/exceedance permission; it records exact bounded proof-train wording and continued blocked claims.

## Current Target Shape

- [x] dense guardian workspace as the primary operator surface
- [x] first clear capability discovery, activation, preflight, and repair for tools, skills, workflows, MCP surfaces, starter packs, installable catalog items, and runbooks from inside that cockpit
- [x] bounded capability bootstrap that can apply low-risk local enable or repair actions from the operator surface while leaving policy lifts, external server enables, installs, and starter-pack activation as explicit operator repair steps, with multi-step privileged repair bundles now gated behind step-by-step execution instead of one-click chaining
- [x] cockpit-native extension authoring and validation for workflows, skills, and MCP configs with diagnostics, save, and repair handoff
- [x] first browser reload and reconnect continuity for the active thread, with explicit fresh-thread semantics and background-activity badges
- [x] explicit cross-surface thread model that links approvals, workflow runs, notifications, queued interventions, and recent interventions back to browser threads
- [x] runtime reach snapshots now show whether browser websocket and native delivery are actually reachable, which route is falling back, and how queued/native continuity should resume instead of leaving reach health implicit
- [x] activity-ledger routing summaries, native thread metadata, and LLM spend attribution that make both live continuation state and day-scale budget use easier to inspect
- [x] packaged browser providers, messaging connectors, automation triggers, node adapters, canvas outputs, workflow runtimes, and channel-routing surfaces that stay visible and governed through the same extension lifecycle
- [x] typed longitudinal memory and explicit guardian state
- [x] additive external memory-provider retrieval, user/project augmentation, query-hinted provider-backed project recall, and provider governance inventory that can augment recall and live modeling without replacing canonical guardian memory
- [x] policy-driven interventions with clear defer / bundle / act / request-approval decisions
- [x] non-browser presence through a first coherent desktop surface, notifications, native reach, and action-card continuation payloads
- [x] reusable workflow composition plus explicit feedback capture and future improvement loops
- [x] workflow diagnostics with stored load errors, step timestamps and durations, error summaries, and recovery hints
- [x] first branch/resume workflow control with checkpoint candidates, lineage metadata, persisted reusable checkpoint state, truthful unsupported-checkpoint fallback, branch-family supervision in the cockpit, resume drafts based on existing inputs, and safer approval-gated resume plans

## Shipped On `develop`

### Core guardian platform

- [x] **External-content model routes (#1111):** Mail reply drafts, meeting
  briefs, guardian opportunity assessment, Work Board proposals and opportunity
  plans, and repository repair each run on their own registered route
  (`mail_reply_draft`, `meeting_prep`, `guardian_opportunity_assessment`,
  `work_board_proposal`, `repository_repair`), declared `external_untrusted`.
  Only the guardian decision stays on `strategist_agent`; its request records
  the observer snapshot (Calendar, window title, screen text) as a separate
  `external_untrusted` part. The slot, priority
  and ledger are unchanged. Route receipts record content origins, Settings
  shows the route change, and rows that name `strategist_agent` still load.
- [x] browser-based guardian workspace as the only supported browser shell
- [x] FastAPI backend with chat, WebSocket, goals, tools, observer, settings, audit, approvals, vault, skills, and MCP APIs
- [x] native macOS observer daemon for screen/window ingest
- [x] **Historical develop baseline:** screen analysis supported configured local or remote inference routes, with optional durable local image/provider-output/analysis artifacts through localhost-only observer inspection endpoints; in the accepted #775 phase, screenshot understanding uses the governed OpenRouter route and records blocked status when policy or proof is missing. Legacy stored `codex_output_path` metadata and the deprecated `/codex-output` route remain read-compatible while new links use `/provider-output`.
- [x] persistent guardian record, vector memory, sessions, and goal storage

### Trust and control

- [x] tool policy modes for `safe`, `balanced`, and `full`
- [x] MCP policy modes for `disabled`, `approval`, and `full`
- [x] approval-gated high-risk actions in chat and WebSocket flows
- [x] explicit execution-boundary metadata and approval behavior surfaced for tools and reusable workflows
- [x] structured audit logging for approval, tool, and runtime events
- [x] secret redaction and scoped secret-reference handling
- [x] secret-reference resolution now stays limited to explicit injection-safe surfaces instead of resolving into arbitrary tool calls
- [x] delegation now keeps generic memory handling separate from vault-backed secret management, with explicit secret/vault routing into a dedicated privileged specialist *(historical eval-harness coverage is retired under `#1521`)*
- [x] authenticated MCP-backed tools now carry source-aware boundary context through approval/audit wrapping, and workflow checkpoint reuse blocks authenticated external-source runs instead of treating them like generic MCP replay
- [x] background process control now exposes explicit session-partition and background-execution trust metadata, and `start_process` requires confirmation even when global approval mode is off so persistent runtime work no longer rides on the generic high-risk approval path

### Execution and integrations

- [x] 17 built-in tool capabilities in the registry
- [x] first capability-overview API that aggregates tools, skills, workflows, MCP servers, blocked-state reasons, and starter packs for one cockpit-readable surface
- [x] capability-overview now also exposes installable catalog items, repair/install actions, recommendations, reusable runbooks, policy-aware starter-pack repair guidance, and machine-readable preflight/autorepair metadata for cockpit/operator use
- [x] shell execution via sandboxed tool path
- [x] browser automation foundation
- [x] filesystem, guardian-record, goals, vault, and web-search tool foundations
- [x] MCP server management and runtime-managed server configuration, with manual bearer-token updates now landing in vault-backed placeholders instead of raw config headers and MCP connect/test audit surfacing the credential source
- [x] execute-code, clarify, todo, session-search, and first-class delegation runtime primitives for deeper Hermes-style operator work
- [x] visible tool execution streaming in chat and agent flows
- [x] first-class reusable workflows loaded from defaults and workspace files, exposed through a workflows API and `workflow_runner` specialist
- [x] starter packs that bundle default skills and workflows into directly activatable operator-facing packages
- [x] skill registry flows, optional skill packs, packaged browser providers, messaging connectors, automation triggers, node adapters, canvas outputs, workflow runtimes, and channel-routing-managed reach through the extension platform
- [x] forced approval wrapping for high-risk and approval-mode MCP workflow paths
- [x] first operator workflow-control layer with workflow list/toggle/reload plus draft-to-cockpit support
- [x] workflow loader/runtime metadata now derive from actual step tools and reject underdeclared workflow definitions
- [x] workflow audit now surfaces structured workflow-run details for cockpit/operator views, including artifact-path lineage and degraded-step visibility
- [x] workflow history endpoint now exposes run arguments, risk level, execution boundaries, approval counts, secret-ref acceptance, and artifact lineage for replay and operator inspection
- [x] workflow history endpoint now also exposes timeline events, replay guardrails, parameterized replay drafts, approval-recovery messaging, pending-approval details, and explicit thread metadata for replay/open-thread control
- [x] workflow approvals and workflow history now persist approval-context snapshots plus context-aware run fingerprints, so replay/resume and approval reuse fail closed when the privileged workflow surface changes
- [x] workflow runtime and history now persist reusable checkpoint context for safe branches, record structured failed-step payloads, and surface checkpoint availability truthfully so the runs API stops advertising retry paths the runtime cannot actually resume
- [x] cockpit workflow supervision now derives parent/peer/child branch families from persisted lineage, so operators can inspect branch families and continue the latest branch directly from the workflow surface instead of reconstructing lineage manually
- [x] operator timeline API now unifies workflow runs, approvals, notifications, queued insights, recent interventions, and surfaced failures into one threaded live operator feed
- [x] activity ledger API now projects workflow runs, approvals, guardian events, audit activity, tool steps, and attributed LLM call spend into one separate accountability feed for the browser workspace
- [x] catalog/install surfaces for skills and MCP servers

### Runtime and observability

- [x] shared provider-agnostic LLM runtime settings
- [x] ordered fallback chains across completion and agent-model paths
- [x] health-aware rerouting away from recently failed targets
- [x] runtime-path-specific profile preference chains across completion and agent-model paths
- [x] wildcard runtime-path routing rules, with exact-path overrides taking precedence
- [x] runtime-path-specific primary model overrides
- [x] runtime-path-specific fallback-chain overrides
- [x] first-class local runtime routing for helper, all current scheduled completion jobs, core agent, delegation, and connected MCP-specialist paths
- [x] managed local lifecycle status now treats PID-plus-owned-listener agreement as the readiness contract; PID-only and listener-only drift are degraded, and `local up` rechecks the whole local stack before reporting the frontend/backend URLs.
- [x] operator database doctor now checks required live operator tables, including `guardian_interventions`, and the guardian-state, M8 guardian-brain, and timeline endpoints degrade with `missing_tables` plus `./manage.sh -e dev local run` repair guidance instead of leaking raw SQLite missing-table errors.
- [x] strict runtime-path provider safeguards for required capability intents plus cost, latency, task-class, and budget guardrails, with explicit degrade-open audit semantics when no compliant target exists
- [x] first simulation-grade provider planning pass that scores candidate routes before execution, makes budget steering explicit, carries per-target live feedback plus production-readiness state into route choice, and surfaces route scores plus simulated-route explanations through runtime audit, operator timeline, and activity-ledger views
- [x] runtime audit visibility across chat, WebSocket, session-bound helper LLM traces, scheduler including daily-briefing, activity-digest, and evening-review degraded-input fallback paths, strategist, proactive delivery transport, MCP lifecycle and manual test API flows, skills toggle/reload flows, observer plus screen observation summary/cleanup boundaries, embedding, vector store, guardian-record file, vault repository, filesystem, browser, sandbox, and web search flows
- [ ] ~~deterministic runtime eval harness~~ — **Historical / retired (`#1521`, `v2026.12.4`):** prior deterministic eval-harness entries covering fallback, routing, core chat, observer refresh/delivery, session consolidation, tool/MCP policy guardrails, proactive flows, delegated workflows, workflow composition, storage, and integration seam contracts (including vault repository, MCP test API, skills API, screen repository boundaries, and degraded-input audits) are superseded by isolated regression/integration tests under the standing [No Evals](./00-project-constitution.md#no-evals-and-provider-free-implementation) boundary.
- [ ] ~~deterministic runtime eval coverage for activity-ledger attribution and imported capability surfaces~~ — **Historical / retired (`#1521`, `v2026.12.4`):** superseded by isolated unit/integration tests for runtime-path spend, packaged reach visibility, and extension governance.
- [ ] ~~deterministic runtime eval coverage for cross-surface continuity~~ — **Historical / retired (`#1521`, `v2026.12.4`):** the 16 `backend-tests` shards in `test.yml` run with `--single-process` to eliminate per-file Python cold-start import overhead (`backend-cross-read` and `quarantine-lane` remain per-file; cross-file leak checks are enforced by `leaks.py`, `state_isolation.py`, and `settings_isolation.py`; `cross_area_reads.py` uses UUID report filenames to avoid collisions).

### Guardian intelligence and proactive behavior

- [x] guardian-record-backed persistent identity
- [x] vector memory retrieval and consolidation
- [x] hierarchical goals and progress APIs
- [x] explicit guardian-state synthesis for chat, WebSocket, and strategist paths
- [x] guardian world model now includes active projects, active constraints, recurring patterns, active routines, collaborators, recurring obligations, project timelines, memory signals, continuity threads, recent execution pressure from degraded workflow/tool outcomes, focus provenance, and judgment risks, not only focus, commitments, open loops or pressure, alignment, and receptivity
- [x] observer salience, confidence, and interruption-cost scoring for observer refresh, guardian state, and proactive policy
- [x] explicit intervention-policy decisions for proactive delivery, including act / bundle / defer / request-approval / stay-silent classifications
- [x] persisted guardian intervention outcome tracking plus explicit feedback capture, including notification acknowledgement and feedback API flows
- [x] evidence-weighted guardian learning that now resolves the strongest live guidance across global, thread, project, and thread-plus-project scopes before arbitrating with durable procedural memory at policy time, can prefer direct delivery or reduce interruptions from weighted delivery evidence, strengthens timing/channel/blocked-state lessons from actual routing outcomes, and emits grounded channel, escalation, timing, suppression, and blocked-state guidance back into guardian state and intervention policy while leaving phrasing/cadence/thread neutral until runtime records those variants explicitly
- [x] guardian state now also emits explicit diagnostics when live outcomes and procedural memory disagree, including whether live evidence is winning, whether durable memory is still overriding live outcomes, and when review-first adaptation is warranted
- [x] long-horizon guardian learning now also treats stale collaborator/obligation/timeline recall and stale execution pressure as contradiction sources against the live project anchor, promotes execution pressure into blocker/open-loop synthesis, tracks multi-day and scheduled outcome spread, and lowers receptivity further when those conflicts line up with negative intervention trends while surfacing explicit goal-alignment, routine, and collaborator watchpoints
- [x] long-horizon guardian learning now also drives abstention policy directly: repeated negative outcome spread can bundle or defer low-urgency guidance, unstable scheduled outcomes can defer routine reviews, and guardian diagnostics surface those abstention pressures explicitly
- [x] guardian world-model synthesis now also arbitrates between competing projects across observer, recent-session, memory, and execution evidence, carries richer canonical project labels forward, and exposes project-anchor ambiguity or drift risk when cross-source evidence stays split
- [x] guardian world-model synthesis now also adds a conservative ambiguity guardrail when competing project anchors overlap with sustained negative intervention trends, so the operator can see when judgment should stay review-first instead of forcing a confident project pick
- [x] guardian world-model synthesis now also carries explicit user-model confidence plus evidence-backed preference-inference diagnostics for interruption, communication, thread, and cadence posture inside the canonical guardian state
- [x] guardian state now also emits explicit intent-uncertainty diagnostics with `clarify`, `proceed_with_caution`, or `defer_or_clarify` guidance when ambiguous referents, split project anchors, split preference evidence, or degraded observer confidence make a confident intervention unsafe
- [x] guardian state now also emits explicit judgment-proof lines for split project evidence, split interaction-style evidence, ambiguous referents, and degraded observer grounding so the canonical guardian prompt carries compact proof of why a judgment stays conservative
- [x] guardian world-model synthesis now also carries live-project cross-thread commitments forward from recent sessions and turns matching execution setbacks into explicit follow-through risk on the same live project instead of leaving that linkage trapped in separate recent-session and audit surfaces
- [x] second-layer salience calibration that promotes aligned active-work signals and allows grounded high-salience nudges to cut through generic high-interruption bundling outside focus mode
- [x] deterministic guardian behavioral proof that grounded high-salience observer state can still deliver through high interruption cost while degraded observer confidence defers before transport
- [x] deterministic guardian behavioral proof that strategist tick can use learned direct/native-delivery bias and still surface the resulting intervention through continuity state
- [x] strategist agent and strategist scheduler tick
- [x] daily briefing, evening review, activity digest, end-of-day goal report, and weekly review surfaces
- [x] observer refresh across time, calendar, git, goals, and screen context
- [x] proactive delivery gating and queued-bundle behavior
- [x] first coherent desktop presence surface with daemon status, capture-mode visibility, pending native-notification state, a safe test-notification path, native-notification fallback delivery when browser sockets are unavailable but the daemon is connected, browser-side inspect/dismiss controls for queued desktop notifications, runtime route-health visibility for ready/fallback/unavailable delivery, a unified continuity snapshot for daemon state, queued bundle items, route reachability, and recent interventions, and an actionable cockpit desktop-shell card for follow-up, dismiss, continue, and fallback inspection flows
- [x] queued native bundles now preserve same-thread resume when every deferred item shares one session, and queued continuity keeps the stored `session_id` even when the matching intervention is no longer in the recent-intervention window

### Current interface surface

- [x] workspace-first browser guardian shell with session rail, guardian-state panel, workflow-run views, interventions feed, audit surface, trace view, pending approvals, recent outputs, operations inspector, artifact round-trip into the command bar, a fixed composer, and live send fallback
- [x] cockpit workflow and artifact inspectors can now draft compatible follow-on workflows directly from existing artifact paths by declared artifact-input type, preserve verified source-run provenance when the lineage window can prove it, surface explicit unresolved-state fallback when it cannot, and compare against related family outputs instead of only inserting generic file-context commands
- [x] cockpit workflow controls now show checkpoint-state visibility plus real branch/retry actions driven by persisted checkpoint candidates instead of generic retry copy
- [x] workflow rows and inspectors can now carry attached approval decisions directly, so operators can approve, deny, continue, or open the relevant thread from the workflow surface instead of jumping to a separate approval pane first
- [x] workflow rows and inspectors now also surface branch-family supervision with parent/peer/child run inspection plus latest-branch continue/open-parent actions instead of leaving branch lineage buried in raw metadata
- [x] grid-snapped draggable panes plus packed persisted `default` / `focus` / `review` layouts with keyboard switching, per-layout save, and per-layout reset now define the main cockpit workspace
- [x] the pane workspace now also supports per-pane close/hide controls, a dedicated Windows menu for visibility and focus, and flatter Godel-style window chrome
- [x] the cockpit now includes a first desktop-shell rail for pending native notifications, queued bundle items, and recent interventions with direct follow-up, continue, and dismiss controls
- [x] cockpit desktop-shell and settings surfaces now also expose shared route-health summaries and continuation metadata for queued/native delivery instead of reconstructing fallback state per surface
- [x] the cockpit now includes a first operator surface for tool/MCP policy state, workflow availability, tools, skills, starter packs, and MCP server visibility with direct reload and activation controls
- [x] the cockpit now also includes a searchable capability palette plus a denser operator terminal for recommendations, repair actions, installable items, reusable runbooks, capability preflight, live operator-feed status, and saved runbook macros
- [x] the workspace now includes a separate Activity Ledger window that links workflow runs, approvals, queued continuity, recent interventions, surfaced failures, tool steps, and attributed LLM calls back to one browser thread model
- [x] activity ledger rows now group request-scoped work into compact parent rows with emoji/icon scanability, child tool or routing rows, and completion summaries so operators can skim what Seraph did without opening raw trace panes
- [x] the operator terminal now also surfaces imported capability reach and extension-governance state, while the activity ledger now shows top runtime-path and capability-family spend buckets for attributed LLM use
- [x] the operator terminal now also surfaces active triage for approvals, workflow branch families, queued guardian items, and degraded reach plus evidence shortcuts for approval context, artifact lineage, and recent trace, with keyboard-first inspect, approve, continue, open-thread, and redirect control over the highest-priority items
- [x] the operator terminal now also surfaces a dedicated workflow-supervision lane with history, lineage, branch-debug, and recovery summaries plus direct continue/use-output/failure/retry/repair/best-continuation actions, and keyboard-first top-supervision inspect control
- [x] the operator terminal now also surfaces a workspace-level workflow-orchestration lane that groups long-running work by session, keeps ambient workflows visible, and lets operators jump back into the correct thread or next-step draft without first opening a specific workflow inspector
- [x] the operator terminal now also surfaces a dedicated team control-plane lane with governance, role, usage, runtime-posture, review-receipt, and approval/workflow handoff summaries so team operations stay inspectable without leaving the cockpit
- [x] the cockpit baseline heartbeat now avoids deep operator fanout; continuity, activity-ledger, workflow-run, control-plane, orchestration, background, M5/M6/M7/M8, guardian-memory, benchmark-proof, engineering-memory, and continuity-graph data load from explicit pane refresh controls with stale/unavailable state visible to the operator
- [x] the tools metadata surface now lists delegation specialists through lightweight descriptors instead of instantiating full specialist agents/models, and tools-policy source-context walks now follow only explicit wrapper attributes so metadata inspection and tests fail closed instead of synthesizing unbounded mock wrapper chains
- [x] the cockpit now restores the last active session on reload, preserves explicit fresh-thread semantics, and marks background thread activity instead of silently resetting to an empty conversation
- [x] larger more readable settings and priorities overlays now support the guardian workspace directly
- [x] capability state, workflow history, the activity ledger, and live status are now visible in the current cockpit surface
- [x] settings and management surfaces for tools, MCP, and system state
- [x] macOS daemon-backed desktop presence card plus browser-side inspect/dismiss controls for native notifications and notification fallback for non-browser proactive reach

### Ecosystem foundations

- [x] `SKILL.md` support and runtime skill loading
- [x] MCP-powered extension surface
- [x] recursive delegation foundations behind a flag
- [x] reusable workflow runtime with tool, skill, specialist, and MCP-aware gating
- [x] governed self-evolution for declarative capability assets with bounded variant generation and review-candidate save paths that stay outside live in-session mutation *(historical eval-receipt wording is superseded by the standing [No Evals](./00-project-constitution.md#no-evals-and-provider-free-implementation) boundary; `#1521`)*

## Still To Do On `develop`

The remaining parity work is feature-first. Do not treat this section as a request for more proof-only endpoints, benchmark suites, or claim-lift gates. Ship the missing user-facing capabilities first; run receipts, claim-ledger updates, source refreshes, broader docs reconciliation, and false-completion scans only in a later claim-readiness phase.

### Runtime and execution

- [ ] broader user-facing live-provider and long-running integration behavior beyond the shipped deterministic REST, WebSocket, observer, delivery, activity-ledger, imported-capability, tool/MCP guardrail, delegated workflow, workflow-composition, and provider-planning contracts
- [x] local Gemma runtime routes now have profile-aware context-budget contracts plus deterministic auto-compaction at both agent-construction and final LiteLLM runtime-call boundaries, preserving the current user turn and recording compaction receipts instead of surfacing predictable raw context-overflow failures.
- [ ] stronger usable execution isolation and privileged-path recovery beyond the current workflow/tool, browser-mode, and connector-boundary pass
- [ ] richer capability installation, recommendation, update, rollback, diagnostics, and recovery flows beyond the shipped catalog/install, runbook preflight, bounded bootstrap flow, extension studio, and imported-reach governance surfaces

### Guardian intelligence

- [ ] stronger learning and feedback loops beyond the current evidence-weighted delivery/channel/timing/blocked-state/suppression layer, the new multi-day and scheduled-outcome watchpoint pass, the first live-versus-durable procedural arbitration pass, and the new inspectable learning-diagnostics layer
- [ ] deeper guardian world modeling, learning loops, and stronger intervention quality beyond the new project/routine/collaborator/obligation-aware world-model layer, explicit project-ranking diagnostics, stale-signal arbitration, the first explicit user-model preference-inference substrate, the first goal-alignment plus routine/collaborator watchpoint pass, the first additive provider-backed user/project augmentation pass, and the first focus-provenance plus contradiction-aware confidence pass
- [ ] stronger salience calibration and confidence quality beyond the first aligned-work/high-salience pass

### Interface and presence

- [ ] broader operator-facing usability, recovery, debugging, and control improvements beyond Batch CB deterministic operator-control receipts, Batch CH recorded-live multi-operator usability receipts, Batch CN bounded task-matrix usability/accessibility receipts, and the current workflow, workflow-supervision, activity-ledger, imported-reach, governance, active-triage, evidence-shortcut, artifact follow-through, broader artifact-source control, and keyboard-first command surfaces
- [ ] richer cross-surface continuity and broader non-browser presence beyond the current desktop presence shell, runtime route-health snapshot, channel routing, messaging connectors, browser mode matrix, automation triggers, node adapters, and canvas outputs
- [ ] stronger explicit threading between ambient observation, workflow runs, native notifications, approvals, and deliberate interaction beyond the new shared thread metadata and continue/open-thread layer

### Workflow and leverage

- [ ] deeper operator-facing multi-session workflow control beyond the new workflow-runs API, typed artifact handoff, artifact source/family follow-through, output/checkpoint/lineage workflow history rows, checkpoint branch controls, replay guardrails, workflow-supervision rows, timeline events, and cockpit workflow timeline
- [ ] stronger extension ergonomics around reusable capabilities and workflows beyond the new cockpit operator surface, starter packs, repair flows, and runbooks

## Practical Summary

- [x] Seraph already has a serious guardian core: memory, observer loop, strategy, tools, approvals, and runtime audit.
- [x] The strongest current moat is guardian-oriented state plus proactive scaffolding, not the UI.
- [x] Execution hardening now also covers scoped extension mutation approvals, connector-backed authenticated mutation planning plus executable bounded adapter actions, explicit trust-boundary payloads across workflow/operator/activity surfaces, operator-visible approval scope metadata, and heavier CI stabilization for long-tail backend/frontend suites instead of only replay blocking plus generic pending-approval rows.
- [x] Batch DT adds bounded post-DP guardian learning and memory gap-closure receipts with `post_dp_guardian_learning_memory_gap_closure_v1`, `long_horizon_learning_quality_v2`, `memory_behavior_ablation_v2`, `memory_provider_operation_v2`, `learning_safety_regression_v2`, `guardian_memory_false_claim_scan_v2`, and `/api/operator/post-dp-guardian-learning-memory-gap-closure`, while solved learning, live-human-outcome superiority, generalized outcome superiority, memory superiority, full memory-provider parity, production-ready, full-parity, and exceeded-reference-system wording remain blocked.
- [x] Batch DU adds bounded post-DP operator debugging and recovery-control receipts with `post_dp_operator_debugging_recovery_control_v1`, `dense_long_work_debugging_v2`, `operator_recovery_slo_v3`, `operator_effort_reduction_v2`, `authority_transfer_integrity_v2`, `operator_audit_accessibility_v2`, `operator_control_false_claim_scan_v2`, and `/api/operator/post-dp-operator-debugging-recovery-control`, while solved operator-control, best/world-class cockpit, approval-transfer solved, tamper-proof audit, formal-certification, production-ready, full-parity, and exceeded-reference-system wording remain blocked.
- [x] Batch DV adds bounded post-DP capability marketplace lifecycle gap-closure receipts with `post_dp_capability_marketplace_lifecycle_gap_closure_v1`, `marketplace_lifecycle_operations_v3`, `package_review_waiver_policy_v2`, `marketplace_vulnerability_monitoring_v2`, `hostile_package_lifecycle_gauntlet_v3`, `marketplace_rollback_quarantine_diagnostics_v2`, `marketplace_secure_host_audit_integration_v1`, `marketplace_lifecycle_false_claim_scan_v2`, and `/api/operator/post-dp-marketplace-lifecycle-gap-closure`, while production-secure marketplace, solved third-party package security, formal package-security certification, full marketplace parity, ecosystem superiority, production-ready, full-parity, and exceeded-reference-system wording remain blocked.
- [ ] The biggest gaps against the reference systems are now missing or immature user-facing capabilities, not another proof layer. Durable orchestration still needs calmer multi-session resume/recovery behavior. Secure capability-host isolation still needs stronger usable boundary controls and recovery. Reach and voice/media still need selected daily-use channel flows that survive outage, consent, abuse, and continuity pressure. Guardian learning and memory still need visible behavior improvement, correction, rollback, and provider-conflict handling. Operator debugging and recovery still need cockpit controls that feel like a real mission-control surface. Marketplace lifecycle still needs understandable install/update/rollback/quarantine/diagnostics flows. Browser/computer-use still needs a stronger workbench, session journal, credential/session boundaries, and site-drift recovery behavior. Broad parity, production-ready, superiority, safe browser automation, full browser parity, solved operator-control, secure/private-by-default, memory-superiority, and reference-system-exceedance wording remains blocked until those feature batches ship and a later claim-readiness phase permits exact wording.
- [x] The post-DP/post-DX trains through EF are closed bounded history under parent [#475](https://github.com/seraph-quest/seraph/issues/475); Epic #736 now owns tracked product-reset work.

## Workstream View

- [ ] Workstream 01: Trust Boundaries is only partially complete
- [ ] Workstream 02: Execution Plane is only partially complete
- [ ] Workstream 03: Runtime Reliability is only partially complete
- [ ] Workstream 04: Presence And Reach is only partially complete
- [ ] Workstream 05: Guardian Intelligence is only partially complete
- [ ] Workstream 06: Embodied Interface is only partially complete
- [ ] Workstream 07: Ecosystem And Delegation is only partially complete
