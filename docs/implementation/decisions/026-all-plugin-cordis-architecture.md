---
id: all-plugin-cordis-architecture
title: "ADR-026: All-plugin Cordis agent architecture"
---

# ADR-026: All-plugin Cordis agent architecture

**Status:** Accepted target, effective on the independently reviewed documentation
merge to `develop`; amended 2026-12-20 for Release 3 D3 under
[#1622](https://github.com/seraph-quest/seraph/issues/1622),
[#1671](https://github.com/seraph-quest/seraph/issues/1671), and
[#1672](https://github.com/seraph-quest/seraph/issues/1672). Runtime migration
and Node.js `runtime/cordis` retirement capabilities remain **Planned** until
their implementing PRs land on `develop`; [Development Status](../STATUS.md)
owns shipped behavior.

**Decision class:** Target runtime composition (refined 2026-12-20 to two-tier
Python + Rust plugin composition with Planned Node.js `runtime/cordis`
retirement); no runtime implementation or stored-data migration is established by
this decision.

**Tracked work:** [#981](https://github.com/seraph-quest/seraph/issues/981),
[#1622](https://github.com/seraph-quest/seraph/issues/1622),
[#1671](https://github.com/seraph-quest/seraph/issues/1671),
[#1672](https://github.com/seraph-quest/seraph/issues/1672).

**Relationship:** Refines the Constitution's four logical responsibilities into
plugin composition. It does not supersede their authority boundaries, ADR-001/003
provider/state ownership, ADR-002 admission scheduling (as amended 2026-12-20),
ADR-035/040 inference (superseding ADR-006/024 and absorbing ADR-025), ADR-008
portability, ADR-036 pinned trust services, or ADR-013/020 package protections.

## Context

The operator selected an all-plugin Cordis architecture on October 8, 2026.
Seraph currently has a Python/FastAPI runtime and React cockpit. Existing
extension registries, skills, capability packs and MCP adapters are useful seams,
but do not mean the runtime is already composed of Cordis plugins.

DeepSeek Harness provides a useful contributor-guide and composition reference.
Its upstream instructions are not Seraph policy, and its vendored, patched Cordis
fork is not interchangeable with a stock Cordis release. The inspected sources
and the limited ideas adopted from them are recorded below.

## Decision

> **2026-12-20 Release 3 D3 precedence note:** The original 2026-10-08 Cordis
> framing immediately below is preserved as architectural provenance and is
> amended by [Amendment 2026-12-20](#amendment-2026-12-20-release-3-d3-two-tier-python--rust-plugin-architecture-and-planned-nodejs-runtimecordis-retirement-1622-1671-1672),
> which takes precedence for the two-tier Python + Rust plugin architecture and
> the **Planned** retirement of the Node.js `runtime/cordis` child runtime.

Compose Seraph's agent runtime from typed plugins (originally framed around
Cordis plugins; refined under D3 below to two-tier Python + Rust composition).
Agent loop and orchestration, goals/policy/authority, capability execution and
tools, model integration, persistence and memory, job scheduling, audit, and
interface/edge adapters are runtime plugin responsibilities. Only the necessary
entry point, composition validation and startup/shutdown wiring remain outside
plugins. Pure types, contracts and utility libraries need not pretend to be
runtime plugins.

The four-layer model remains a separation of responsibilities, not four large
packages or an exception allowing a monolithic guardian runtime outside typed
plugin composition:

| Logical responsibility | Plugin composition responsibility |
| --- | --- |
| Guardian kernel | Goal/policy/planning/intervention and memory-coordination services, including the agent loop, supplied by trusted plugins |
| Capability runtime | Typed capability registration, durable jobs, approvals, execution enforcement, checkpoints, artifacts and bounded admission supplied by trusted services/plugins |
| Model fabric | Governed inference route, transport, capability proof and accounting services/plugins; providers supply inference only |
| Interfaces and edges | Cockpit/API/transport and consented-context adapters consuming typed services; never independent authority or canonical state owners |

“All-plugin” describes composition, not optionality. Policy, authentication,
authority, durable ownership and accounting enforcement remain mandatory trusted
services for work that depends on them. They are not user-disableable controls
that can be bypassed by selecting another plugin.

### Service, configuration and lifecycle contract

- Define typed service interfaces and data contracts. Each service has an
  explicit owner, required/optional dependencies and a bounded public surface.
  Declare dependencies rather than locating peers through ambient globals or
  importing their private state. Service availability never substitutes for
  authenticated authority to invoke it.
- Validate plugin configuration before activation and expose invalid/missing
  dependencies as actionable states. Reuse settings, vault references and
  existing policy revisions rather than creating raw env switches or putting
  credentials in generic plugin configuration. A config update cannot silently
  expand permissions or restore revoked consent.
- Let the composition bootstrap validate required service identities and
  readiness before admitting governed work. Missing, unhealthy or disposed
  enforcement blocks dependent work; optional adapter failures leave independent
  core work usable and show degraded/blocked state. The bootstrap has no parallel
  policy engine or separate agent loop.
- Each plugin owns its registrations, timers, listeners, tasks, resources and
  shutdown obligations. Stop new admission before quiescence, cancel or drain
  within original bounds, dispose owned resources and preserve durable recovery
  receipts. Dependency loss fences late work and adoption. Unknown cleanup or
  cost remains Unknown/blocked; unloading cannot erase liability or justify
  replay. Seraph must implement and test this policy rather than assume Cordis
  disposal alone proves cleanup or always propagates cleanup failures.
- Extension points register typed capabilities, approved inference/transport
  adapters or bounded event consumers under the owning service contract. Events
  are notifications, not authorization or a second job queue. Model output and
  external messages remain untrusted input through the same validation boundary.

*(Historical 2026-10-08 framing — superseded by D3 below for Node.js runtime
selection)* Official Cordis source supports explicit dependency declarations,
service registration, configuration handling and lifecycle-owned effects. These
are composition primitives, not a guarantee that an application meets the
preceding Seraph requirements. Exact package choice, supported APIs and version
pins require their own reviewed implementation contract; no API recipe is
mandated here.

### Three distinct trust boundaries

| Category | Trust and execution rule |
| --- | --- |
| Trusted runtime plugins | Reviewed application code in the trusted runtime. May implement mandatory services but cannot bypass their authority contracts. In-process loading/dependency injection is not sandboxing. |
| Reviewed authored capability packs | Keep ADR-013/020 exact package/version/content/schema/runtime bindings, review and activation, finite grants, sandbox/profile enforcement, output verification, quarantine/revoke/uninstall and recovery. Loading an authored package as a trusted runtime plugin (whether Cordis or Python/Rust) is not permitted by this decision. |
| External adapters and MCP integrations | Cross explicit network/process/credential boundaries; validate external data, declared capability and current consent/approval on each governed operation. Adapter installation or provider credentials grant no authority. |

No dynamic marketplace, arbitrary plugin import, unrestricted discovery, implicit
plugin installation or new trust grant follows from this ADR. Reviewed application
deployment and reviewed authored-package activation remain distinct processes.
Dependency injection cannot contain malicious code, revoke an already leaked
credential, or replace OS/process/network isolation. The migration must select and
verify any isolation boundary it needs; unsupported profiles remain blocked.

### Amendment 2026-12-20 (Release 3 D3: Two-tier Python + Rust plugin architecture and Planned Node.js `runtime/cordis` retirement, #1622, #1671, #1672)

On 2026-12-20, aligning with Roadmap Epic
[#1622](https://github.com/seraph-quest/seraph/issues/1622) (which froze new
Node.js `runtime/cordis` child-process expansion while pivoting native edge,
shell, and MCP-host capabilities to `seraph-rs`), the operator approved refining
ADR-026's target runtime composition to a **two-tier Python + Rust** plugin
architecture:

- **Tier 1 — Python core/brain (`backend/`):** hosts the guardian kernel,
  canonical transactional store, authority/approvals/consent, credential vault,
  append-only audit trail, durable jobs/scheduler, model fabric, and typed
  Python plugin/service seams.
- **Tier 2 — Rust edge/shell/MCP host (`seraph-rs/`):** hosts the native
  cross-platform Tauri 2 application shell (`seraph-app`), OS-level desktop/mobile
  daemon and capture/audio/hotkey hooks (`seraph-daemon`, `seraph-core`), and
  the native MCP adapter host (`seraph-mcp-host`), communicating with Tier 1
  over explicit authenticated contracts (`seraph-protocol`) without becoming a
  second canonical store or authority owner.
- **Preserved ADR-026 / ADR-036 plugin-architecture contract:**
  - **Typed services** (`seraph.<noun>.vN` contracts with explicit owners,
    schemas, and error contracts);
  - **Fenced epochs** (`RuntimeCompositionState` monotonic epoch and SQL CAS
    fencing so changed, draining, or missing owners fence admission, effect,
    checkpoint, private read, and adoption);
  - **Explicit dependency declarations** and bounded plugin-owned lifecycle
    cleanup (no ambient globals or silent cross-module reach-around);
  - **Three distinct trust boundaries** (trusted runtime plugins, reviewed
    authored capability packs under ADR-013/020, and external adapters / MCP
    integrations); and
  - **Fail-closed pinned trust services** (the `seraph-trust` bundle defined in
    [ADR-036](./036-dsh-style-plugin-structure.md): `seraph.state.v1`,
    `seraph.authority.v1`, `seraph.audit.v1`, `seraph.tasks.v1`,
    `seraph.inference.v1`, `seraph.vault.v1`, `seraph.python-host.v1`
    (`provider_worker_host`), execution guard, and operator authentication
    remain pinned and fail closed when absent, unhealthy, or disposed; aligning
    [ADR-036](./036-dsh-style-plugin-structure.md) and
    [ADR-035](./035-near-tee-hosted-inference-only.md) text with D1–D3 is
    tracked follow-up work under [#1671](https://github.com/seraph-quest/seraph/issues/1671)).
- **Planned retirement of Node.js `runtime/cordis` (`#1622`, `#1671`):**
  Expanding the Node.js `runtime/cordis` child runtime and its IPC proxy
  wrappers is frozen, and retiring the Node.js `runtime/cordis` child process in
  favor of direct in-tier Python plugin composition plus the Rust `seraph-rs`
  tier is **Planned**. Existing `runtime/cordis/` and
  `backend/src/runtime_plugins/` slices remain active on `develop` (owned by
  [Development Status](../STATUS.md) and the
  [Current App Guide](../12-current-app-guide.md)) until reviewed retirement
  slices migrate their remaining Cordis-owned domains cleanly across fenced
  epochs without dropping state, receipts, or unresolved liabilities.

### Preserved Seraph invariants

- Canonical goals, memory, jobs, artifacts, approvals and audit stay Seraph-owned.
  Persistence plugins implement the existing logical ownership and durable
  contracts, not one database or ledger per plugin. Retain identity, provenance,
  backup/restore, encryption/private readback, revocation fences and recovery.
- Inference uses governed NEAR AI TEE-hosted models under ADR-035 or the
  operator's own checked and pinned server under ADR-040 (including the
  **Planned** 2026-12-20 D2 opt-in Setup Wizard local model pack and
  `local_onnx` CPU embeddings), with explicit slot/purpose, consent,
  capabilities and honest trust disclosures, behind `seraph.inference.v1`.
  OpenRouter is retired by policy. No silent provider/slot/model fallback or
  provider-owned agent runtime is introduced.
- Preserve the single shared admission broker, priority, deadlines,
  cancellation, idempotency, authoritative cost evidence (with no Seraph-side
  cost limit per ADR-037), per-slot uncertain/blocked isolation, and unresolved
  liabilities. On shipped `develop`, the in-flight bound is one across all
  providers; under the **Planned** 2026-12-20
  [ADR-002](./002-one-gpu-serial-priority-scheduling.md) D1 amendment,
  single-GPU local servers (`SERIAL_LOCAL_GPU`) keep `max_inflight=1` with
  cooperative preemption (excluding only other `SERIAL_LOCAL_GPU` ops), remote
  HTTPS slots (`CONCURRENT_REMOTE`) support bounded concurrency (`max_inflight`
  1..8, default `4`, `interactive_reserve` default `1` with
  `0 <= interactive_reserve < max_inflight`) under the same single broker, and
  `local_onnx` CPU embeddings run off the GPU mutex and outside remote
  inference admission. Plugin/provider boundaries never create extra lanes,
  independent budgets, or blind retries.
- Observation, data egress, execution, result adoption and learning remain
  separate permissions. Check current original authority before the relevant
  effect/adoption/read; restart or reload never renews expired authority.
  Capability completion still requires real governed execution, evidence/readback
  and explicit memory update or `no_learning`, with operator-visible recovery.
- Core operation stays CPU-capable on macOS and Linux without model servers,
  GPUs, VLM wrappers, native capture or optional sandbox services. Optional
  platform profiles show their actual readiness/proof independently. Runtime
  traffic uses approved APIs; SSH remains administration only.

## Migration Boundaries And Open Decisions

This documentation batch does not add dependencies, plugin packages, a runtime
loader, compatibility shims, provider calls or data migration. Current module
owners and managed lifecycle remain authoritative until reviewed implementation
milestones replace them. New work should expose clear ownership/contracts and
bounded lifecycle seams without preemptively rewriting the current application.

Resolve the following in separately tracked migration design/implementation:

- *(Superseded / historical under the 2026-12-20 D3 amendment, `#1622`, `#1671`, `#1672`)* Exact Cordis distribution/version and whether any fork is necessary; importing DeepSeek's patched fork or package names was never adopted, and Node.js `runtime/cordis` is now frozen and marked for **Planned** retirement.
- *(Superseded / historical under the 2026-12-20 D3 amendment, `#1622`, `#1671`, `#1672`)* Runtime language/process boundaries and how retained Python/native execution integrates with a Node.js Cordis child process; D3 settles the two-tier Python (`backend/`) + Rust (`seraph-rs/`) runtime boundary over authenticated `seraph-protocol` contracts and plans retirement of the Node.js `runtime/cordis` IPC bridge.
- Package/service granularity, composition validation, dependency failure rules,
  configuration transitions and any upgrade/reload support. Hot reload is not a
  shipped guarantee or an acceptance requirement inherited from upstream.
- Ordered vertical migration and `runtime/cordis` retirement slices,
  coexistence/fencing, compatibility and rollback, plus state-format/schema
  changes only if independently justified. Do not copy an upstream persistence
  format or move the canonical workspace.

These are implementation choices within the selected all-plugin target, not an
invitation to revisit policy, portability or canonical ownership. Execution
sequencing and review status belong in issues/PRs/Project, not this document.

### Typed service bridge core (#1007)

The [#1007](https://github.com/seraph-quest/seraph/issues/1007) core slice
implements the fourteen typed service identities (`seraph.<noun>.v1`, Context
keys `seraphAuthority` ... `seraphSourceExtraction`) and the fixed 34-method
inventory as forwarding-only Cordis providers. A provider call is a bounded
callback inside one original Python-issued invocation, admitted only for a
method in that invocation's frozen reviewed closure. Python's finite dispatcher
re-resolves the job, lease, fence, deadline, composition owners and authority
before any private bytes or effect, and the child's answers are accepted only
when they equal the result Python itself sealed or recorded durably.

One `RuntimeCompositionState` row per runtime domain records the owner
(`legacy`/`cordis`), a monotonic epoch, the composition digest, `ready`,
`draining` or `blocked` state and an audit recovery receipt. A Cordis-bound job
stores its immutable dependency vector; the canonical job CAS repeats it as an
SQL predicate, so a changed, draining or missing owner fences admission, effect,
checkpoint, private read and adoption. Cutover is a fenced compare-and-set that
only increases the epoch (rollback is another higher epoch) and refuses an epoch
change while a leased attempt is bound to the prior owner.

Methods without a native owner in this slice return a typed, operator-visible
`blocked` result (the runtime status lists them). Under
[#1064](https://github.com/seraph-quest/seraph/issues/1064) slices S1, S3, and
S4, `memory.forget`, `memory.applyReviewed` (`accept` and `reject`), and
`memory.propose` run through the Python owner
(`backend/src/runtime_plugins/memory_mutations.py`) under the dispatcher's
immediate writer lock while cockpit HTTP routes stay native; under the
2026-12-20 D3 amendment above, `runtime/cordis` expansion remains frozen and
future retirement slices migrate these typed memory contracts to direct in-tier
Python composition without dropping receipts or tombstone invariants. The
deferred Memory composition-snapshot/census/frame-accounting amendments recorded
on #1007 are not implemented by this slice. Current app details are in the
[current app guide](../12-current-app-guide.md#cordis-typed-service-bridge-1007).

### Guardian research composition (#1008)

[#1008](https://github.com/seraph-quest/seraph/issues/1008) is the first
capability composed from Cordis providers rather than forwarding proxies: the
research service delegates planning to an injected goal-plan provider and
execution to the guardian consumer, and source extraction selects interchangeable
format providers from closed profile config. Providers propose; Python remains
the validator, artifact owner and transport/consent owner, and pins every job
to the reviewed package/profile digests. Missing providers are typed blocks,
never a fallback. Details are in the
[current app guide](../12-current-app-guide.md#cordis-guardian-research-1008).

## Verification

This decision requires source/path/link and contradiction checks, both docs
contract scripts, documentation typecheck/build and an independent review of the
cumulative changes. Review findings and their disposition are recorded with the
owning issue/PR; acceptance does not establish runtime or isolation proof.

Independent content review on **2026-10-08** found no material findings in the
contributor guide and target-composition changes. The accepted review refinements
keep runtime plugins separate from authored packs, distinguish inspected source
from executed evidence, and preserve current implementation and provider scope.
This is documentation/architecture review, not runtime or isolation acceptance.

Future migration and `runtime/cordis` retirement slices must prove one complete
operator journey through actual two-tier Python + Rust plugin composition,
including start/stop and dependency loss; missing mandatory pinned trust
enforcement failing closed; wrong/revoked/expired authority; fenced epoch
cutover and retirement without orphaned leases; shared admission broker
priority/bounds; durable jobs/artifacts/audit; no replay after uncertain
effects; readback, memory/no-learning and operator-visible recovery. Verify
platform claims on their actual hosts. Retain state and unresolved liabilities
across restart/rollback; do not weaken checks to make the new composition pass.

## Consequences

Composition makes extension ownership explicit but adds dependency/lifecycle and
trusted-code supply-chain risks. Refining the target to a two-tier Python + Rust
architecture and planning the retirement of the Node.js `runtime/cordis` child
runtime removes a third runtime process and its IPC proxy tax once retirement
slices ship, while preserving typed services, fenced epochs, explicit
dependencies, three trust boundaries, and fail-closed pinned trust services.
The selected architecture does not reduce Seraph's enforcement burden. Existing
shipped behavior remains described by [Development Status](../STATUS.md) and the
[Current App Guide](../12-current-app-guide.md).

## Inspected Sources And Adaptation

Inspected on **2026-10-08**:

- DeepSeek Harness commit `5badb15009ae1756c3afe0ae0cef1faafc290ccc` (2026-10-03):
  [agent guide](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009ae1756c3afe0ae0cef1faafc290ccc/AGENTS.md),
  [architecture](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009ae1756c3afe0ae0cef1faafc290ccc/docs/architecture.md),
  [vendored-framework notice](https://github.com/deepseek-ai/deepseek-harness/blob/5badb15009ae1756c3afe0ae0cef1faafc290ccc/vendor/README.md).
  Adapted annotated repository navigation, practical command conventions and
  explicit plugin composition/lifecycle ownership. Did not adopt its directory
  layout, launch commands, package names, provider policies or persistence format.
- Official Cordis commit `f8ea3cd50f1a5724e8e715995bcde131c9c12b2c` (2026-09-08):
  [registry](https://github.com/cordiverse/cordis/blob/f8ea3cd50f1a5724e8e715995bcde131c9c12b2c/packages/core/src/registry.ts),
  [service reflection](https://github.com/cordiverse/cordis/blob/f8ea3cd50f1a5724e8e715995bcde131c9c12b2c/packages/core/src/reflect.ts),
  [events/effects](https://github.com/cordiverse/cordis/blob/f8ea3cd50f1a5724e8e715995bcde131c9c12b2c/packages/core/src/events.ts),
  [runtime lifecycle](https://github.com/cordiverse/cordis/blob/f8ea3cd50f1a5724e8e715995bcde131c9c12b2c/packages/core/src/fiber.ts).
  Used to check dependency, service, configuration and lifecycle primitives;
  framework capability does not establish Seraph implementation or security.
