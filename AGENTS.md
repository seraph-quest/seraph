# Agent Guidelines

## Standing Operator Direction: No Evals

Do not propose, plan, create, or run evals unless the operator explicitly asks
for them (paid or unpaid campaigns, benchmarks, harness research, quality
corpora, model judges, synthetic substitutes, or canaries). Do not make evals a
feature, migration, activation, merge, or release gate.

Implementation and acceptance must make zero paid, live, free-tier,
alternate-provider, or local-model inference calls and must not use ambient
credentials. Disable or intercept external inference at the transport boundary.
Isolated regression, integration, and security tests, local effects/readback,
and independent code review remain required; tests establish the checked
mechanics, not model quality or competitive superiority. Build capabilities
from ordinary task traces, explicit corrections, and skills; do not revive
cancelled [#771](https://github.com/seraph-quest/seraph/issues/771) (`#736`
excludes it). This direction does not disable product inference for ordinary
operator-approved tasks under existing consent, grants, and routing contracts.
See the
[canonical boundary](docs/implementation/00-project-constitution.md#no-evals-and-provider-free-implementation).

## Start Here

Seraph is a local-first proactive guardian and operator cockpit owning goals,
policy, capabilities, memory, durable work, and audit; model providers supply
inference only. Architecture follows **two-tier Python + Rust** plugin
composition under [ADR-026](docs/implementation/decisions/026-all-plugin-cordis-architecture.md)
(typed services, fenced epochs, explicit dependencies, three trust boundaries,
fail-closed pinned trust services). `NativeCompositionHost` (`native` mode) is
default; legacy Node.js `runtime/cordis` is frozen for **Planned** retirement
and retained only for explicit `cordis_legacy` opt-in.

| Authority | Purpose |
| --- | --- |
| [Project Constitution](docs/implementation/00-project-constitution.md) & ADRs | Sole target/product authority |
| [Current App Guide](docs/implementation/12-current-app-guide.md) | Topology, journeys, lifecycle |
| [Development Status](docs/implementation/STATUS.md) | Shipped/Partial truth & limits |
| [Documentation Contract](docs/implementation/08-docs-contract.md) | Ownership & docs checks |
| [.agents/README.md](.agents/README.md) | Packets, handoffs, recovery |

GitHub issues, PRs, and the Project own execution state. `docs/research/` is
dated evidence, never accepted targets. `docs/docs/` is historical archive.
`CLAUDE.md` is a compatibility pointer to this guide.

## Repository Layout

```text
backend/        FastAPI app, src/, config/, tests/, scripts/, pyproject.toml, uv.lock
frontend/       React/TS cockpit (src/components/, src/hooks/, src/lib/), package.json
seraph-rs/      Rust workspace (protocol, mcp-host, daemon, core, Tauri seraph-app)
packages/       Shared React UI (@seraph/pixel-ui)
companions/     Optional selected-text browser companion
mcp-servers/    External-service MCP adapters
docs/           implementation/, research/, docs/ (legacy), src/
scripts/        Repo checks and ops helpers
manage.sh       Lifecycle entry point; env.*.example; docker-compose.*.yaml
.agents/        Roles, packets, handoff/recovery; .codex/ skills
```

Ignored `.agent-worktrees/` and `.agent-evidence/` hold local checkouts and
private receipts (never `/tmp` for retained work).

## Commands And Prerequisites

Requires Python 3.12+ (`uv`), Node `^20.19.0 || ^22.12.0 || >=24.0.0` for
frontend (`>=20` for docs). Docker and native sandbox/browser tools apply only
to selected execution profiles.

| Purpose | Dir | Command |
| --- | --- | --- |
| Dev config | root | `cp env.dev.example .env.dev` (only if absent) |
| Backend deps | `backend/` | `uv sync --locked --group dev` |
| Frontend/docs deps | `frontend/` or `docs/` | `npm ci` |
| Local lifecycle | root | `./manage.sh -e dev local up\|down\|status\|run` |
| Service logs | root | `./manage.sh -e dev local logs backend\|frontend` |
| Focused backend test | `backend/` | `uv run pytest tests/<file>.py` |
| Backend typecheck ratchet | `backend/` | `uv run python ../scripts/check_backend_types.py` (pinned Linux/3.12 mypy; `scripts/typecheck_baseline.json`) |
| Focused frontend test | `frontend/` | `npm test -- src/<path>.test.ts --maxWorkers=1` |
| Frontend typecheck/build | `frontend/` | `npm run build` (`tsc -b && vite build`) |
| Docs contract & claims | root | `python3 scripts/check_docs_contract.py && python3 scripts/check_strategy_claims.py` |
| Docs typecheck/build | `docs/` | `npm run typecheck && npm run build` |
| Determinism ratchet | root | `python3 scripts/check_test_determinism.py` (`--update` to lower; `--rename OLD NEW`) |
| Stress/classify/triage | `backend/` | `uv run python scripts/determinism_lanes.py stress\|classify\|triage ...` |
| Whitespace | root | `git diff --check` |

No Ruff/frontend lint script is configured in these manifests. Do not weaken
assertions, deadlines, or fixtures, and never run tests against an operator
workspace. Default local UI: `http://127.0.0.1:3001`, backend:
`http://127.0.0.1:8004`. Production requires HTTPS (`./manage.sh -e prod host up`
or private Compose); plain HTTP `local` is dev-only.

## Owning Modules

| Task | Start here |
| --- | --- |
| Chat, turns, streaming | `backend/src/api/chat.py`, `backend/src/api/ws.py`, `backend/src/agent/`, `packages/pixel-ui/src/`, `frontend/src/hooks/useWebSocket.ts` |
| Inference, routes, accounting | `backend/src/model_fabric/`, `backend/src/llm_runtime.py`, `backend/src/api/model_fabric_settings.py`, `backend/config/settings.py` |
| Tasks, scheduling, guardian | `backend/src/work_board/`, `backend/src/scheduler/`, `backend/src/guardian/`, `backend/src/workflows/` |
| Goals, memory, persistence | `backend/src/goals/`, `backend/src/memory/`, `backend/src/db/`, `backend/src/workspace/`, `backend/src/artifacts/` |
| Auth, approvals, vault, audit | `backend/src/auth/`, `backend/src/security/`, `backend/src/approval/`, `backend/src/vault/`, `backend/src/audit/` |
| Tools, packs, integrations | `backend/src/tools/`, `backend/src/native_tools/`, `backend/src/extensions/`, `backend/src/execution/`, `backend/src/integrations/`, `mcp-servers/` |
| Screenshots, selected context | `backend/src/observer/`, `backend/src/api/selected_context.py`, `seraph-rs/crates/seraph-daemon/`, `companions/selected-text/` |
| Settings and UI truth | `backend/src/api/settings.py`, `frontend/src/components/SettingsPanel.tsx`, `frontend/src/lib/` |
| Lifecycle and config | `manage.sh`, `env.dev.example`, `env.prod.example`, `backend/production_preflight.py`, `backend/native_host.py` |

## Testing & Determinism Rules

- **Determinism ratchet (`#1217`, `#1218`):** `scripts/check_test_determinism.py`
  ratchets sleeps, elapsed-time checks, timeout skips, direct `settings`/`os.environ`
  edits, `get_session` patches, and raw `Popen` against
  `scripts/test_determinism_baseline.json` (counts only go down). Synchronise on
  events/gates; only `@pytest.mark.realtime(reason=...)` exempts sleeps/clock checks.
- **Clock seam (`#1225`):** `CLOCK_SEAM_MODULES` read time and arm timers only
  via `src.utils.clock.get_clock()`. Tests use `fake_clock` (`tests/support/clock.py`).
- **DB fixture (`#1222`, `#1241`):** use `db` (`backend/tests/support/db.py`).
  Never patch `get_session`; use `install_session_factory`/`install_fake_session`.
  A test that connects to the canonical engine fails.
- **Globals & leaks (`#1223`, `#1235`, `#1244`):** register module-level mutables
  in `backend/tests/support/process_state_registry.py`; spawn tasks via
  `src.utils.background.track_task`; read httpx bodies via
  `src.utils.http_body.closing_body` and `request.stream()` via `aclosing`.
  Pytest enforces `--strict-markers`, treats `ResourceWarning`/unraisables/never-awaited
  coroutines as errors, and runs 240s/420s watchdogs. Per-file leak exceptions
  are banned (`#1235`); exceptions go only in `backend/tests/support/leaks.py`
  with an issue. Use `get_remote_inference_admission_broker()` / `use_inference_broker`.
- **CI & flaky triage (`#1220`, `#1493`):** CI runs affected areas
  (`scripts/ci_changed_areas.py`); keep `backend/tests/cross_area_reads.txt` exact.
  Changed tests run 20x under contention (no retries). Run
  `determinism_lanes.py triage <node id>` before calling a test flaky; max 10
  `@pytest.mark.quarantine(issue=N)` (exit requires 50/50 stress pass).

## Architecture, Model & Security Rules

- Reproduce root cause before patching; trace endpoint and frontend binding;
  verify config as loaded by the real launcher. Extend existing owners first;
  avoid broad new tools/APIs/queues. Keep authority and side effects in backend
  owners; avoid hidden global state.
- Update owning `docs/implementation/` docs when topology, lifecycle, settings,
  or user-visible behavior changes. Never present open-branch work as shipped
  `develop` truth.
- Never commit secrets, captures, databases, or private evidence; never print
  secrets. Quote shell-sensitive values in `.env.*` (`manage.sh` sources it).
  Preserve canonical workspace ownership, additive migrations, backups, and
  lock ordering; never reset operator data to fix a test.
- **Model routing ([ADR-035](docs/implementation/decisions/035-near-tee-hosted-inference-only.md), [ADR-040](docs/implementation/decisions/040-operator-own-model-server.md), [ADR-042](docs/implementation/decisions/042-near-deployment-attestation.md), [ADR-037](docs/implementation/decisions/037-no-local-cost-limits.md)):** slots target
  only NEAR AI TEE-hosted models (closed allowlist; default, all slots disabled)
  or the operator's own OpenAI-compatible server (loopback/private/Tailscale,
  zero-cost receipts). Opt-in local packs (`llama.cpp` `--host 127.0.0.1` with
  Seraph-owned child reaping, `local_onnx` CPU embeddings with dimension-validated
  LanceDB namespace) require explicit operator click/consent, reviewed SHA-256
  manifest pins (`PENDING_REVIEW` fails closed), `trust_env=False`, no redirects,
  byte caps, zero custom kernels, zero ambient credentials, zero startup probing,
  zero external egress, clean lexical FTS5 fallback when uninstalled/disabled,
  and visible tamper errors (never masquerading as uninstalled). Implementation
  and tests never call the operator's server or download local packs. OpenRouter
  is retired (no new contact). No fallback between providers/slots/models.
  Providers remain inference-only; no coding-agent runtime may replace Seraph
  authority. Seraph sets no cost limit (`ADR-037`).
- **Attestation & grants ([ADR-042](docs/implementation/decisions/042-near-deployment-attestation.md), [ADR-044](docs/implementation/decisions/044-session-low-risk-write-grants.md)):** `UpToDate` TCB is the
  fail-closed default and non-overridable across the closed sensitive set
  (vault/secret/bearer refs, screenshot vision, canonical embeddings, private
  connector payloads, private doc comparison, repo code). Operator-only
  `allow_outdated_tcb` (unmodifiable by agents/tools/`SESSION_LOW_RISK`; toggling
  immediately invalidates cached route bindings) applies strictly to non-sensitive
  chat slots with zero secret/credential refs, keeping `tee_verified=false`,
  `tcb_status="OutOfDate"`, and amber disclosure. Plaintext SSE streaming
  withholds tool execution, durable adoption, voice/TTS, caches, and follow-up
  context until terminal receipt verification succeeds (retract/quarantine on
  failure). `SESSION_LOW_RISK` allows only local unsent drafts (never remote
  Gmail/M365/Slack provider draft API calls) and bounded local note appends
  inside an explicit operator-configured note vault root, with explicit opt-in
  and auto-expiry on revoke, session end, or process restart; exact-digest
  approvals stay mandatory for sends, remote drafts/mutations, deletes,
  unbounded file overwrites, repo/vault/policy/`allow_outdated_tcb`/shell/memory
  mutations.
- **Admission ([ADR-002](docs/implementation/decisions/002-one-gpu-serial-priority-scheduling.md)):** single shared bounded admission broker; no lane
  per plugin/provider. `near_tee` uses `CONCURRENT_REMOTE` (`max_inflight`
  1..8, default 4, `interactive_reserve` 1, enforcing
  `0 <= interactive_reserve < max_inflight`, rejecting `1, 1`); `own_server` uses
  `SERIAL_LOCAL_GPU` (`max_inflight=1`, cooperative interactive preemption);
  `local_onnx` runs off the GPU mutex. Preserve original deadlines,
  cancellation, idempotency, durable request/spend records, and per-slot
  uncertain/blocked isolation. Background analysis must not starve chat.
- **Composition ([ADR-026](docs/implementation/decisions/026-all-plugin-cordis-architecture.md)):** `runtime/cordis` expansion is frozen. Pinned
  trusted policy/authority services fail closed; loading a plugin grants no
  authority. Report effective runtime state (`/api/runtime/status` describes
  `chat_agent`, defaults in `default_*`). CPU hosts remain usable without GPU;
  SSH is admin only.

## Intake, Branches & Review

- Every non-trivial change needs a tracked issue (search open and closed first)
  before commit/PR/completion.
- Branch from and target `develop` (`feat/` or `fix/`); never commit directly
  to `develop` or `main`. Follow an epic integration ADR only when required;
  [ADR-005](docs/implementation/decisions/005-epic-integration-branch-workflow.md)
  covers the completed `#736` epic only, not new unrelated work.
- Open one aggregate **ready** PR (no draft unless requested). Promote
  `develop` to `main` only on explicit user request. Keep issues as the Project
  item (`Todo` → `In Progress` → `PR=Open` / `Code Review=Pending` → `Done`).
- Independent review is mandatory before merge and after every substantive
  update; check unsupported claims, trust/privacy/memory boundaries, scope,
  docs/code/Project contradictions, and false completion. Record dispositions;
  self-approval does not count.
- Do not revert unrelated edits, broaden scope, or use `/tmp` for retained
  work/evidence. Checkpoint on feature branches in `.agent-worktrees/`.

## Validation & Completion

Prefer observable receipts over code inspection; keep local, mocked, hosted,
and historical proof distinct. Never claim state changed without a confirming
tool receipt. CI is advisory for ordinary feature PRs when noisy, but CI
failures are blockers at `develop` → `main` or release.

| Change | Required proof |
| --- | --- |
| Topology/lifecycle | Managed status, health, logs/URL |
| Chat/routing | API/WS effective-route receipt (intercepted transport) |
| Streaming UI | Backend frames, reducer/render test |
| Settings/UI truth | Endpoint payload + frontend binding test |
| Scheduling/admission | Priority/non-starvation, serial bound, recovery tests |
| Security/trust | Negative/fail-closed proof + residual risk |
| Docs/architecture | Links, contradiction check, both docs scripts, docs typecheck/build |
| GitHub/Project | Issue/PR/item IDs and post-mutation readback |

A capability is **Shipped** only with an observable vertical slice (typed I/O,
declared policy/limits, bounded owner/idempotency, governed execution, durable
receipts/audit, verification/readback, explicit memory/no-learning result, and
operator-visible success/degraded/blocked/recovery states).
