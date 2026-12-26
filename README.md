<h1 align="center">Seraph</h1>

<p align="center">
  <strong>Your goals. A guardian that grows with you.</strong><br />
  Building a local-first, self-improving AI guardian.
</p>

<p align="center">
  <a href="https://github.com/seraph-quest/seraph/actions/workflows/test.yml?query=branch%3Amain"><img src="https://github.com/seraph-quest/seraph/actions/workflows/test.yml/badge.svg?branch=main" alt="Tests on main" /></a>
  <a href="backend/pyproject.toml"><img src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white" alt="Python 3.12" /></a>
  <a href="frontend/package.json"><img src="https://img.shields.io/badge/React-19-149ECA?logo=react&logoColor=white" alt="React 19" /></a>
  <a href="https://github.com/seraph-quest/seraph/releases/latest"><img src="https://img.shields.io/github/v/release/seraph-quest/seraph?color=8B5CF6" alt="Latest release" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-22C55E" alt="MIT License" /></a>
</p>

<p align="center">
  <a href="https://seraph.quest">Website</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="https://docs.seraph.quest">Documentation</a> ·
  <a href="#the-self-improving-guardian-vision">Vision</a> ·
  <a href="https://github.com/seraph-quest/seraph/discussions">Community</a>
</p>

Seraph brings goals, permitted context, research, tasks, and memory into one
workspace. Give useful work a place to continue: review opportunities in your
Inbox, follow progress on the Work board, and help Seraph learn what helps you.

<div align="center">
  <video src="https://github.com/user-attachments/assets/b4624170-0982-475e-b1ad-709a92a21f24" width="900" controls></video>
</div>

<p align="center">
  <a href="https://github.com/user-attachments/assets/b4624170-0982-475e-b1ad-709a92a21f24"><strong>Watch the workspace demo</strong></a><br />
  <sub>Recorded on an earlier cockpit build. See the <a href="docs/implementation/12-current-app-guide.md">Current App Guide</a> for today's interface.</sub>
</p>

---

## Seraph Today

**Status: Partial — usable workflows, with the broader guardian vision still in development.**

| | What you can do |
| --- | --- |
| 🎯 **Keep goals in view** | Bring goals, tasks, conversations, and evidence together; inspect progress and recover interrupted work. |
| 🔎 **Find relevant signals** | Assess changes from public source watches you select. Review cited opportunities in the Inbox, with attention limits. |
| 🛠️ **Turn evidence into work** | Preview and accept bounded research, browser checks, reports, repository repair, and selected document workflows. |
| 🌱 **Teach it what helps** | Give explicit Helpful / Not helpful feedback, review preference recommendations, and separately adopt or roll back memory changes. |
| 🧩 **Extend your workspace** | Use skills, MCP adapters, reviewed procedures, and capability packages, plus optional consented desktop context and integrations. |

Available workflows depend on permissions, configuration, and host support.
See [Development Status](docs/implementation/STATUS.md) for exact limits and
[v2026.12.4 release notes](docs/implementation/30-release-2026-12-21.md) for the
v2026.12.4 hardening, Release 3 wiring, dead-code cleanup, and upgrade notes.

## Quick Start

**Python 3.12 · [uv](https://docs.astral.sh/uv/) · Node.js 24 · npm**

The core runs on a CPU host. No GPU or local model server is required.
Running a model slot on your own OpenAI-compatible server is an optional
choice under [ADR-040](docs/implementation/decisions/040-operator-own-model-server.md)
(Planned; see Development Status), never a prerequisite.

For a fresh development checkout:

```bash
git clone https://github.com/seraph-quest/seraph.git
cd seraph
# Linux: use an installed Python 3.12, not one that uv downloads (skip on macOS)
uv venv --python-preference only-system --python 3.12 backend/.venv
uv sync --project backend --locked --group dev
npm ci --prefix frontend
npm ci --prefix runtime/cordis --ignore-scripts
cp env.dev.example .env.dev
./manage.sh -e dev local up
./manage.sh -e dev local status
```

The `uv venv` line matters on Linux: some Python builds that uv downloads lack
functions the agent-command sandbox needs, and agent commands are then blocked
(`python_build_unsupported`). It uses your system Python 3.12, or a python.org
release built on this machine. To repair an existing install, stop Seraph,
delete `backend/.venv`, then run the `uv venv` and `uv sync` lines again.

Open the **[cockpit](http://127.0.0.1:3001)** or
[API documentation](http://127.0.0.1:8004/docs). The core starts without a provider
key. To turn chat on, open **Settings → Model**: the Model card at the top says
whether chat works and shows the one control that fixes it (a NEAR API key, a
model, or your explicit OK that NEAR sees messages as plain text). Seraph sets
no spending limit of its own: set limits in your NEAR account. Vision and embedding have separate controls under **Advanced and
diagnostics** on the same tab.

**Upgrade note:** chat now runs on the Cordis agent loop by default, so chat
requires the Cordis runtime (Docker images and `./manage.sh -e dev local up`
already build it). On the first start after upgrading, Seraph moves chat to the
Cordis loop once. If the runtime is missing, Seraph starts management-only
(sign-in, status, settings and the vault) and shows the exact fix instead of
falling back. Settings → Diagnostics → Runtime host can roll
chat back to
the legacy loop (and cut it over again); a rollback is never undone by a restart,
but the legacy loop does not run in a management-only start either.

Goal discovery (programme research) runs through the reviewed Cordis host. It
needs Node 22.12+ or 24.x (npm 11.8.0, bundled with Node 24.13.1): put it on PATH
or set `CORDIS_NODE_PATH` in `.env.dev`. After the `npm ci` above, `local up`
builds `runtime/cordis` when needed (it never installs dependencies) and the
backend starts the host. Without it, Seraph starts
management-only: chat, scheduled work, channels and discovery are off, and the
launcher and the cockpit show the exact fix;
`./manage.sh -e dev cordis build` repeats the build.

Agent commands (`run_command`, `start_process`) run in a
[bubblewrap](https://github.com/containers/bubblewrap) sandbox on Linux,
including the Docker backend (on an AppArmor host, first run
`sudo deploy/apparmor/load.sh`). On macOS `run_command` runs in the Seatbelt
sandbox and `start_process` is refused
(`process_isolation_unavailable:macos_listeners_not_supported`, #1129);
Windows is blocked (`platform_unsupported`;
[ADR-038](docs/implementation/decisions/038-agent-process-sandbox.md)).

For a single-command local install, upgrade, or uninstall (validates Python
3.12+, `uv`, and Node.js `^20.19.0 || ^22.12.0 || >=24.0.0` + `npm` without
curl-piped downloads; preserves existing `.env.dev` and workspace data):

```bash
./scripts/install_local.sh --install --dry-run   # preview with zero mutations
./scripts/install_local.sh --install             # create .env.dev (0600) if absent & sync backend
./scripts/install_local.sh --upgrade             # atomic SQLite backup before syncing backend
./scripts/install_local.sh --uninstall           # remove runtime caches; keep workspace & .env.dev
```

Pass `--skip-node-check` for backend-only headless installs. On macOS,
`./scripts/install_local.sh --install-launchd` writes a loopback-only
(`127.0.0.1`) `~/Library/LaunchAgents/quest.seraph.local.plist` with no
embedded secrets and loads it via `launchctl` (remove with
`--uninstall-launchd`; use `--launchd-dir <path>` to write without loading).
The local installer does not claim signed binaries or remote auto-updates.

Use `./manage.sh -e dev local run` for a foreground session, particularly in
managed development shells. Stop with `./manage.sh -e dev local down`.
Preserve your existing `.env.dev` when returning to an installed workspace.

<details>
<summary><strong>Setup, data, and inference</strong></summary>

Local-first means Seraph owns your canonical goals, memory, jobs, artifacts,
and history. It does not mean inference is offline. Ordinary text, vision,
and embedding use NEAR TEE-hosted models (per NEAR's catalog, not verified by
Seraph) under ADR-035; NEAR receives requests in plaintext and OpenRouter is
retired. ADR-040 (Planned) adds a per-slot choice of your own
OpenAI-compatible server instead of NEAR; it is off by default and never a
fallback. The optional NEAR HTTPS text
capability is disabled by default, requires separate setup and consent, and
sends provider-readable plaintext.

The managed launcher owns environment loading and process lifecycle.
This quick start is for local development; see the
[Current App Guide](docs/implementation/12-current-app-guide.md) for
authentication, optional adapters, recovery, and production requirements.

For production, the recommended install is the native host
(`./manage.sh -e prod host build`, then `./manage.sh -e prod host up`): the
backend runs on loopback behind your own HTTPS ingress on the same host,
serves the built cockpit, and runs agent commands in the bubblewrap sandbox
on Linux. Docker (`./manage.sh -e prod up -d`) stays supported and runs agent
commands in the same sandbox once the `seraph-backend` AppArmor profile is
loaded on AppArmor hosts. See
[Native host production](docs/implementation/12-current-app-guide.md#native-host-production-1138).

</details>

## The Self-Improving Guardian Vision

Seraph should feel like a guardian angel: understand your goals, priorities,
constraints, and progress; connect permitted context with relevant developments;
and prepare or perform useful work before you ask, within the authority you give it.

Imagine a speaking opportunity that fits your talk goal, a paper that unblocks
what you are learning, or a project obstacle caught early with a practical
response ready to review. The ambition is useful initiative across days—with
less setup, repeated explanation, and unnecessary interruption.

**Self-improving means learning under your control.** Explicit feedback and
verified outcomes should improve suggestions, procedures, and capabilities
through reviewed, reversible changes. Today's learning is bounded; generalized
source discovery, open-ended follow-through, and measured improvement across
unfamiliar tasks remain ambitions. Success alone does not authorize learning
or broader permissions.

The [Project Constitution](docs/implementation/00-project-constitution.md)
defines this direction and its accepted boundaries.

<details>
<summary><strong>Try the current guardian loop</strong></summary>

1. Choose a Goal, select relevant public source watches, and enable a finite
   guardian policy with attention limits (spending limits are set in your NEAR
   account).
2. Inspect a cited opportunity when a qualifying change arrives. Low-confidence
   or irrelevant assessments stay quiet.
3. Preview and accept a supported browser-check or evidence-report plan in Work.
   Review any required approval, then inspect the result and its sources.
4. Mark the opportunity Helpful or Not helpful. Review any resulting preference
   separately before adopting it into memory; you can reverse it later.

The current loop starts with sources you choose. Relevance alone does not
authorize execution, and delivery does not count as positive feedback.

</details>

## What We're Building Toward

<!-- outcome-use-cases:start -->
- Turn goals into prioritized plans, scheduled work, and evidence-backed progress reviews.
- Monitor consented desktop context and produce searchable summaries that help the operator reflect and recover focus.
- Continuously research operator-selected topics and connect material findings to active goals and decisions.
- Execute bounded software-engineering and knowledge workflows with approvals, artifacts, checkpoints, and audit receipts.
- Continue one trusted conversation across the cockpit, paired voice, and paired messaging surfaces.
<!-- outcome-use-cases:end -->

## Explore and Contribute

| For | Start here |
| --- | --- |
| **Running Seraph** | [Current App Guide](docs/implementation/12-current-app-guide.md) · [Support](SUPPORT.md) |
| **Understanding the project** | [Development Status](docs/implementation/STATUS.md) · [Project Constitution](docs/implementation/00-project-constitution.md) |
| **Building with us** | [Contributing](CONTRIBUTING.md) · [Agent guidelines](AGENTS.md) · [Documentation Contract](docs/implementation/08-docs-contract.md) |
| **Questions and ideas** | [GitHub Discussions](https://github.com/seraph-quest/seraph/discussions) · [Issues](https://github.com/seraph-quest/seraph/issues) |

The current runtime is Python/FastAPI with a React cockpit. The accepted
[all-plugin Cordis architecture](docs/implementation/decisions/026-all-plugin-cordis-architecture.md)
is **Planned** migration work.

Contributions that make the guardian more useful are welcome. Track substantial
work, use a feature or fix branch, validate the behavior, and obtain independent
review before merging. Report vulnerabilities through the [Security policy](SECURITY.md).

---

<p align="center">
  Released under the <a href="LICENSE">MIT License</a>.
</p>
