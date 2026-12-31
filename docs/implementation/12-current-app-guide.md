---
slug: /current-app
title: Current App Guide
---

# Current App Guide

## Current Implementation And Cordis Target

The application described here runs the existing Python/FastAPI backend and
React cockpit. [ADR-026](./decisions/026-all-plugin-cordis-architecture.md) accepts
an all-plugin Cordis agent-runtime composition target; its migration capabilities
are **Planned**. Continue using the current managed commands, workspace and
operator controls. The architecture decision by itself does not install Cordis,
replace the runtime or migrate stored data. The separately implemented optional
lifecycle host below does not migrate the agent loop or canonical ownership.

### Reviewed optional Cordis lifecycle host

This is the implementation contract for [#1006](https://github.com/seraph-quest/seraph/issues/1006)
under [ADR-026](./decisions/026-all-plugin-cordis-architecture.md). Availability
requires a revision containing its independently reviewed implementation merge;
receipts before that merge establish only the implementation under review.

The private `runtime/cordis/` npm package uses stock **Cordis 4.0.0-rc.10**,
integrity `sha512-xG90nPNQxR272cC4lR/m5LHevegIJvdddQBlKdEAdGz3n+zgH5lsgkg8o9fc2P3T/f+pO5D7FN1HZvkNBiABnw==`,
**npm 11.8.0**, and **Node 22.x from 22.12.0 or Node 24.x**. The frontend and
docs retain their own manifests and lockfiles. Install this package's locked
dependencies explicitly with that npm version (`npm ci --ignore-scripts
--omit=optional --no-audit --no-fund` inside `runtime/cordis/`), then build through
the managed command. Missing dependencies are a setup condition, never a reason
to install packages during app startup. The installed toolchain and package are
reviewed trusted application code, not a sandbox for arbitrary same-user code.
The lockfile SRI verifies stock package bytes during `npm ci`; the reported
`package_digest` binds host files/build and lock metadata, not unpacked
`node_modules`. Runtime trust includes that reviewed installation and excludes
malicious code changes by the same user.
[Stock Node 22.12.0](https://nodejs.org/en/download/archive/v22.12.0) bundles npm
10.9.0, so install **npm 11.8.0** explicitly before this package setup (for
example, `npm install --global npm@11.8.0` in your selected operator toolchain;
see [npm's explicit-version/global install contract](https://docs.npmjs.com/cli/v11/commands/npm-install/)).
Put that installation's actual `bin` directory before version-manager shims on
`PATH`, so `npm` resolves to its trusted `npm-cli.js` file, then use the
managed build command below with the absolute reviewed Node 22 executable.
The build checks its bundled npm first and falls back to a separately installed,
trusted JavaScript CLI on `PATH` only when it reports exactly 11.8.0. It executes
that CLI through the reviewed Node binary, never through a shell wrapper.
Missing or wrong npm stays a visible setup block; the managed build installs
nothing. Node 24's matching bundled npm remains preferred.
Managed version checks and builds pin npm's documented
[`--prefix`](https://docs.npmjs.com/cli/v11/using-npm/config/#prefix) to this
package, excluding parent workspace configuration. A package `.npmrc` or a file
at either reserved `.absent-user-npmrc`/`.absent-global-npmrc` path (including a
symlink) blocks the build with `npm_configuration_unreviewed`; remove that
unreviewed configuration before retrying. Operator npm configuration is not
loaded by these managed commands.

```bash
./manage.sh -e dev cordis status
./manage.sh -e dev cordis build
./manage.sh -e dev cordis probe
```

These finite commands accept `--node /absolute/path/to/node` for an explicitly
selected reviewed binary, do not persist the choice, and do not load `.env.dev`,
provider credentials, or the operator workspace. `status` is package preflight,
not live readiness. `build` uses already installed pins with no installation or
network fetch. `probe` starts, checks, quiesces, shuts down and positively reaps
the same production host without starting the API, database or provider. The
ordinary app remains managed through `local run/up/down/status`; its lifespan
automatically attempts this optional host only against the fixed reviewed
profile and validated build. Missing or unsupported Node (including 22.11), a
missing/stale build, invalid configuration or a failed child blocks dependent
Cordis readiness while the existing Python core and settings remain usable.

Each explicit `/api/runtime/status` refresh reads the current owned child's
required-service readiness over the same bounded control pipe, with one original
deadline of at most four seconds (below the browser's five-second budget).
`readiness.state=verified` and its Unix-millisecond `checked_at` describe that
successful readback only. Cached diagnostics are `unknown`; failed, expired or
capacity-blocked refreshes retain historical details without claiming Ready.
There is no periodic poll. A disposed required plugin fiber fails the child's
actual readiness check, and a hung child loses readiness within the deadline.

Python owns one directly spawned trusted child using a fixed absolute entrypoint
and working directory, closed inherited descriptors, and only `LANG=C.UTF-8`
and `TZ=UTC` in the child's environment. It inherits no `NODE_OPTIONS`,
`NODE_PATH`, home/config paths or credentials. Two anonymous pipes carry the
protocol; bounded stderr is separate. There is no listener, discovery, tunnel,
dynamic import, runtime installer or hot reload. The literal profile allows only
release-pinned reviewed plugin IDs and closed configurations/dependencies.
Profile changes require drain/dispose/restart and cannot grant authority.

Frames are four raw big-endian uint32 length bytes followed by 1..1048576 UTF-8
JSON bytes without a delimiter. Both sides reject duplicate keys, unknown
fields/methods, malformed or incomplete frames, nonfinite values, depth above 16
and more than 4096 nodes. Integer fields use actual safe JSON integers. Each boot
has a fresh 32-byte random nonce, exact package/composition digests and independent
strictly consecutive sequences starting at 1. Request IDs bind to those sequences;
responses require a matching unresolved request and identity/deadline. The closed
envelope is `protocol`, `boot_nonce`, `request_id`, `seq`, `kind`, `method`,
`invocation_ref`, `composition_epoch`, `composition_digest`, `package_digest`,
`deadline_at`, and `payload`. Unix-millisecond deadlines bound controls to 5 seconds
and unresolved calls to 32. Stderr is limited to 64 KiB per boot.

Only `bootstrap.hello`, `runtime.ready`, `runtime.status`, `runtime.quiesce`,
`runtime.shutdown` and `invocation.cancel` are admitted here. Lifecycle controls
have null invocation reference and null composition epoch. Cancellation requires
a bounded nonempty invocation reference and returns false for an unknown
invocation. Typed service frames are described in the
[service bridge section](#cordis-typed-service-bridge-1007); the host itself
creates no second authority, job queue, inference lane or agent loop.

Admission closes before shutdown. The parent drains/cancels within 10 seconds or
the original earlier deadline, then uses TERM, a 2-second wait, KILL and positive
reap when required. Each owned resource is registered before acquisition.
Application resource cleanup is recorded independently from Cordis plugin-fiber
disposal, because upstream contains disposal errors and root-fiber disposal is
a restart operation. Unknown cleanup remains blocked and retains ownership;
restart cannot erase it. Current host resources are process-local, so positive
OS reap proves their pipe/timer/listener destruction even if graceful Cordis
disposal was unconfirmed.

The authenticated `/api/runtime/status` exposes the redacted `cordis_runtime`
snapshot as a **lifecycle_host**, including actual profile/plugin readiness,
recovery reason and independent cleanup/disposal state. Settings shows this state
without disabling artifact controls during host or metadata failures. It exposes
no nonce, PID, stderr, credentials or environment values. This host does not
change the effective `chat_agent` route or the Python owners of authority,
canonical storage and the shared serial inference lane.

Focused implementation checks cover real stock Cordis service registration and
dependency loss, framing/parser attacks, stale boot/replay/unsolicited output,
bounded admission/deadlines, stale builds, unknown cleanup and repeated actual
child reaping. A keyless managed Linux x64 probe was also executed with inherited
IPv4/IPv6 socket creation denied. This is Linux-host lifecycle/security proof,
not a native macOS receipt or inference/provider proof. macOS remains a peer
core-host target; unsupported optional native proofs do not block independent
core operation.

### Cordis typed service bridge (#1007)

[#1007](https://github.com/seraph-quest/seraph/issues/1007) adds fourteen typed
service plugins to the reviewed profile: `seraph.authority.v1`, `goals`,
`tasks`, `capabilities`, `inference`, `memory`, `artifacts`, `audit`,
`research`, `conversation`, `scheduler`, `connections`, `agent-loop` and
`source-extraction` (Context keys `seraphAuthority` through
`seraphSourceExtraction`). Contracts live in `runtime/cordis/src/contracts/` and
providers in `runtime/cordis/src/plugins/`. Providers carry no state or policy:
a provider call is a callback inside the one original invocation Python sent,
carrying that invocation's reference, composition epoch and original deadline
(ordinary calls are capped at 30 seconds and never renewed). Python admits a
callback only for a method in that invocation's frozen reviewed closure
(at most 16 callbacks per call); other methods get a typed `blocked` result.
Profile entries use the literal registry order with a closed per-plugin
configuration schema (currently empty); the host plugin is required, service
providers may be marked optional or omitted, and an absent provider's methods
return `service_provider_not_composed`. Each reported plugin state carries a
digest of its plugin ID, required flag, configuration and reviewed build-file
hashes; Python recomputes it from the verified build manifest and fences the
boot on any mismatch, so jobs can pin provider/config identity.

Service frames carry a positive `composition_epoch` and canonical
`invocation_ref`; payloads use closed schemas of canonical references, never
paths, SQL, URLs or plugin-asserted authority. Python's
`runtime_plugins/dispatch.py` admits a call only for a job it admitted itself
with a server-derived composition binding, after writing a protected invocation
witness under that job's live lease. Every call re-resolves, in one immediate
SQLite writer: the witness, attempt, lease owner, fencing token, deadline, the
bound composition owners and authority. `operator-root` requires the original
live, unrevoked Root session and unchanged grants; `goal-programme` validates the
current programme/grant/goal binding through the existing programme owner and
ignores issuing-browser expiry. A failed check returns a typed `blocked` result
before private bytes or effects.

`runtime_composition_states` holds one row per runtime domain (owner
`legacy`/`cordis`, monotonic epoch, digest, `ready`/`draining`/`blocked`,
recovery audit receipt). Startup seeds `legacy` epoch 1 only into an empty
table; a partial inventory stays partial so missing owners keep denying calls.
Cordis-bound jobs persist `composition_binding_json`, and the canonical job CAS
repeats it, so a draining, changed or missing owner fences claims, heartbeats,
checkpoints, artifacts, effects and successful completion. Stopping transitions
(`failed`/`cancelled`) and stale-job recovery are not composition-fenced, so an
old-epoch job can still be stopped. Owner transitions require the workspace
maintenance fence: `ready -> draining` stops admission; a strictly higher-epoch
`blocked` state follows only when no leased attempt is bound to the old owner,
and it marks accepted/queued jobs bound to that owner `blocked`
(`composition_owner_changed`, listed in the recovery receipt). `ready` requires a
boot proof: the fixed legacy digest, or for `cordis` the currently admitting
host whose verified build reports exactly that domain's plugin digest and whose
child reports that provider running. Rollback
is a new epoch and never revives blocked jobs.

Native owners in this slice: `authority.resolve`, `goals.read`, `tasks.admit`
(reports the idempotent admission and whether it was replayed),
`tasks.inspect`, `tasks.checkpoint` (only admission-sealed checkpoint refs),
`tasks.cancel`, `capabilities.list`/`describe`, `connections.inspect`,
`memory.retrieve` (owner list-safe redacted summaries only), and
`artifacts.stage`/`adopt`/`read` plus `audit.append` for the temporary read
journey (and, for guardian research, the bounded callbacks described in
[Cordis guardian research (#1008)](#cordis-guardian-research-1008)). That journey admits one `runtime_service_read_v1` job, performs the
read, stages the sealed result as a private 0600 workspace file (intent before
effect), adopts and reads it back, appends one `runtime_service_observed` audit
event and settles the job with explicit `no_learning`. Only a keyed result
digest and a non-private projection are ever persisted, in the job row and in
that file: a `memory.retrieve` result keeps each record reference and a keyed
digest of its served text, never the text itself, so a forget, revoke or backup
leaves no read-result copy to scrub (#1100). The digests are HMACs under a
per-install key derived from the vault key, which backups never archive, so a
retained digest cannot confirm a guessed forgotten summary. The completion
transaction rechecks each record through the owner's list-safe summary path,
which reads the tombstone ledger directly. A record forgotten, redacted or
tombstoned mid-journey (including a restored row whose reapply is still
pending) blocks the job with `native_memory_record_withdrawn`; an edited record
blocks it with `native_memory_record_changed`, and unavailable redaction with
`native_memory_redaction_unavailable`. The read is then not served. The child's answer to
each call must equal the result Python sealed for it (the read's answer must
match its sealed digest; task answers must equal
the value Python builds from the durable job row, including the checkpoint
receipt's recorded revision); any difference blocks the job with
`native_child_result_mismatch`, and only Python-owned values are returned. An
exact retry reuses the same job and never re-executes; an interrupted stage
stays visibly unresolved as an `intent` effect.

`memory.forget` has a Python owner since #1064 (slice S1):
`runtime_plugins.memory_mutations.execute_memory_mutation`, with no production
caller yet; the cockpit forget, archive and delete routes stay native (ADR-003).
A forget through Cordis is always the irreversible canonical tombstone
(delete/export semantics, never the reversible archive) and requires
`acknowledge_irreversible: true`. Admission runs the memory routes' operator
gate (an authenticated, unrevoked `operator` principal bound to its Root
session, holding `capability_execute`, source role `operator`) and rechecks
inside its own writer that the memory exists and belongs to the Root's session
(`native_memory_unknown`, `memory_owner_session_unbound`,
`memory_owner_session_forbidden`). It then admits one `runtime_service_memory_v1`
job on the `base` branch, whose closure is the method alone. The one crossing
carries only the job reference. The callback re-resolves authority, the lease,
fence and composition vector, then tombstones through the existing session-pure
owner in the dispatcher's own writer (a SAVEPOINT), and in the same
transaction writes the sealed ids-only result, the `cordis-memory:result`
checkpoint receipt (`effect_committed: true`, `inference: none`) and a
`memory_forgotten` audit row (`operator_label: delete_permanently`). As with the
native delete, the tombstone clears every `MemorySnapshot` row. After commit the
snapshot cache is invalidated and the derived-vector purge runs, reported as
`derived_vector_purge` `covered` or `pending`. A second callback
(`native_memory_replay_denied`), a wrong reference
(`native_memory_reference_not_bound`) and a memory callback under any other job
kind (`native_memory_candidate_not_bound`) are refused. A child answer that
differs from the seal blocks the job with `native_child_result_mismatch`, and
the refusal reports `effect_committed: true`. Completion reads the tombstone
back (`native_memory_readback_mismatch` otherwise) and does not re-require the
Root after the effect committed.

`memory.applyReviewed` has the same Python owner since #1064 (slice S3), for
the `accept` and `reject` review actions only, again with no production caller;
the cockpit review route keeps every action, and `edit_accept`, `rollback` and
`recover` stay cockpit-only (`native_memory_review_action_unsupported`). The
request names the proposal, the action, the proposal, task and goal revisions
and the preview digest the operator reviewed (missing:
`native_memory_preview_digest_required`), plus an optional decision effect,
correction target and preferred capability. The candidate keeps the preview
digest only as a MAC over the proposal, its revision, the digest and the Root
session, under a per-install key derived from the vault master key
(`seraph.cordis-memory-mutation.v1`; unavailable:
`native_memory_mutation_key_unavailable`, nothing admitted or applied).
Admission rechecks the proposal inside its own writer with the owner's codes
(`native_memory_proposal_owner_mismatch`, `native_memory_proposal_not_accepting`,
the stale revision, task, goal and preview codes, the specialised-review codes)
and refuses a correction target the proposal carries but the request did not
name (`native_memory_correction_target_unseen`). The callback rechecks the MAC
against the current row (`native_memory_proposal_changed`) and then runs the
session-pure M5 core `apply_memory_proposal_action_in_session` in the
dispatcher's writer, which writes its own audit row
(`memory_learning_accepted`, `memory_corrected` or `memory_learning_rejected`).
Owner refusals map to `native_memory_<code>` from a fixed list, anything else
to `native_memory_mutation_rejected`. A journal-key outage or an expired
proposal commits the owner's recorded recovery state and seals the job
`blocked` (`native_memory_accepted_binding_unavailable`,
`native_memory_proposal_expired`) with `effect_committed: true`. The result is
`{record_ref: accepted memory or proposal, receipt_ref: audit event}`
(`reviewed_update`). Completion reads back an accept (accepted, the same
acceptance binding by MAC, the memory in the Root's session) or a reject
(rejected at the sealed revision). Every routed core runs on the callback's
one session after `BEGIN IMMEDIATE`, so the cores' contract that their caller
holds SQLite's writer lock holds; a test probes the lock while the core runs.

`memory.propose` has the same Python owner since #1064 (slice S4), again with
no production caller; the cockpit proposal route stays native. The closed
request names only `task_id`, `expected_task_revision` and `attempt_id` (no
candidate text or optional overrides). Admission rechecks inside its own writer
that the task exists, belongs to the Root's principal and session, is not an
`opportunity-preference` task and matches `expected_task_revision`. The
callback runs the session-pure M5 core `create_memory_proposal_in_session`
inside the dispatcher's immediate writer (a SAVEPOINT) and seals only IDs,
revision and status/reason codes (never preview text or unkeyed digests).
`proposed` and `blocked` proposals (including stale-goal and journal-key outage
recovery rows) return `succeeded` with `proposal_only` and
`{proposal_ref, revision, state}` plus a verified readback receipt;
`no_learning` proposals commit and seal `blocked` with `effect_committed: true`
and no readback receipt. Completion reads the proposal back in the Root's
session. In M6 control receipts (`src/memory/superiority.py`, #1064 S5),
irreversible tombstones (Cordis `memory.forget` and native
`memory_live_control_propagate_delete_export`) report
`action: delete_permanently`, `mode: tombstone`, `irreversible: true` and
`operator_label: delete_permanently`, distinct from reversible archive
(`action: forget`, `mode: archive`, `irreversible: false`) and redact
(`action: forget`, `mode: redact`, `irreversible: true`).

All other methods (`tasks.settle`,
`research.*`, `conversation.*`,
`agent-loop.*`, `scheduler.*`, `connections.invokeBoundAdapter`,
`source-extraction.extract`) return a typed `blocked` reason as Python callbacks
(`research.*` and `source-extraction.extract` are Cordis-owned since #1008 and
only originated by Python; `capabilities.invoke` and `inference.request` have
governed Python owners since #1018), also listed in
the runtime status `native_services` block. No HTTP route yet exposes the bridge
to the browser, and the Memory composition-snapshot accounting amendments
recorded on #1007 are not implemented. The acceptance tests deny every Python
socket connection/DNS lookup and give the child no network configuration, but
they do not OS-sandbox the Node child's own network access. Transient SQLite
contention inside one callback (`database is locked`/busy, connection-pool
timeout) is a typed per-call `blocked` result, `native_owner_storage_busy`: the
owner writer rolled back with no partial effect, the read journey blocks only
that job with that reason, the boot keeps admitting, and the runtime status
`native_services` block counts `transient_failures` (cumulative for the backend
process, across host boots). Contention after `artifacts.stage` wrote its file
is not reported as busy: the stage stays an unresolved intent with
`native_artifact_owner_operation_unproven` and is never re-executed. If the job
cannot even be marked blocked under persistent contention, it is left for
stale-lease recovery. Other storage faults and
any protocol, digest or authority violation still fence the whole host boot.

## Task conversation continuity

The bounded [#1021](https://github.com/seraph-quest/seraph/issues/1021)
continuation journey is **Shipped** in this milestone contract. Availability
requires installation of the reviewed milestone merge. The chat list includes a
task picker. Local context shows canonical status,
bounded task title and remaining intent, the current blocker, verified output
references, selected private reference counts, unanswered input,
the next permitted local review action and unresolved effects separately.
Missing narrative summaries use a bounded factual canonical timeline; no model
summary or provider call is needed. Open Work for full history and output controls.

**Continue in new chat** creates an owned conversation referencing the same
task ID. It does not create another task or change its revision. Selecting
historical Task and Goal records through ownership recovery permits read-only
context in a new login; historical transcripts and unselected artifacts remain
private. Continuing a recovered task renews no grant, approval, budget, effect or
model-egress permission. Current scope review remains required in Work.
The assistant context status reports that boundary separately. Existing direct
and agent chat compilers share one current-authority helper: only the current
Root's owned task facts and permitted opaque references enter the next prompt.
Selecting history grants no assistant access to its facts or sources. A selected
source reference requires current packet adoption and current per-source model
permission; private-source classification is independent from model permission.
Up to four corrections recorded through the authenticated operator comment
endpoint are readable locally with their canonical references. The packet checks
original task owner/Root authorship and the matching canonical provenance event
and current body integrity. Worker, review and older unclassified comments remain
neutral task notes in Work. Correction bodies and integrity hashes remain
local-only; the assistant receives their opaque IDs and timestamps plus an
explicit local review requirement. No correction body, source body or historical transcript is
copied into the task handoff. Ordinary current and recent chat transcript context
also requires the live current narrowed chat principal, current owned
conversation and model grant. Unscoped service/report calls receive no transcript
context; historical Task selection selects no transcript.
Deleted or changed output bytes invalidate the displayed reference. A stale
revision prompts context reload without replaying the previous chat action.
Recovery rollback removes access on the next context read.

Focused proof: `test_task_conversation_continuity.py` covers authenticated
SQLite links, replay, stale revisions, owner conflicts, selected recovery and
rollback, local artifact readback/deletion, bounded metadata and additive
migration. Literal intercepted async and streaming transports confirm the same
factual handoff and request digest as the agent context compiler; missing grants,
revoked Roots and recovered history block assistant context. Canonical evidence
adoption/revocation controls which source refs are included without copying text.
`SessionList.test.tsx` covers mocked continuation and visible recovery.
These provider-free mechanical checks establish no model-quality or live-provider
claim. The Python lifespan owns service activation and shutdown; this journey
does not introduce a Cordis bridge.

## Finite public goal programmes

The finite authority controls under [#1003](https://github.com/seraph-quest/seraph/issues/1003)
and [ADR-027](./decisions/027-standing-public-goal-programmes.md) are available
on `develop` revisions containing the independently reviewed implementation
merge. This section describes that post-merge control scope, which does not
include discovery or digest execution. Supply a separate public
brief locally, preview the exact public-web/local-artifact/inference-request
limits, and explicitly accept a daily programme lasting at most seven days.
Private goal text is never copied into this brief automatically. No query, URL
or output path is required. Missing provider policy shows a blocked programme.
Since #1284 ([ADR-037](./decisions/037-no-local-cost-limits.md)) a programme has
no inference dollar allowance and a new programme stores none. A one-time
startup step pauses every programme that is not ended and whose stored
`max_inference_microusd` is exactly 0 (reason `programme_paused_no_allowance`,
note "Paused: it had no inference allowance. Resume it to run."); it is keyed on
the stored value, not a date, and **Resume** lets the programme run. A programme
saved with a positive allowance keeps running with no limit. The former
`programme_zero_budget` and `programme_allowance_exhausted` reasons are no
longer produced.

The original finite grant may outlive browser logout/expiry. Pause/revoke or
stable identity revocation stops new contacts and adoption; Goal/route correction
requires renewed review. Expiry produces a passive review state.
Saving a preview with a changed public brief immediately pauses the old
programme; abandoning that review does not restart it. An unchanged-brief
renewal pauses its predecessor on acceptance. A new login
cannot renew old authority; exact pause/revoke needs separately acknowledged
stable-owner recovery. The authority milestone alone does not run discovery or
produce a digest.

The public discovery executor under
[#1004](https://github.com/seraph-quest/seraph/issues/1004) is **Partial** until its
whole native execution and recovery implementation is independently reviewed and
merged. Its current Python owner accepts one occurrence for the current UTC day,
using the original finite programme, native job queue, artifact owner and cost
ledger. There is no catch-up after downtime. The fixed path plans at most three
queries, searches the fixed DuckDuckGo HTML route, selects at most four manifest
items, and prepares a cited local brief and inert checklist. Each occurrence has
the original deadline of at most 300 seconds and at most four governed inference
requests. Spend across every daily occurrence is recorded for display only
and is not compared with an allowance (ADR-037). Narrower accepted plan limits
apply to the actual query, result, source and inference counts and declared
output bytes. Search uses each plan's per-request
time and response-byte cap within the original deadline. The fixed four-stage
graph consumes whole original physical outputs; alternate graphs and JSON
pointers are unsupported rather than silently ignored. Planning and source
extraction run only through the composed Cordis research roles described in
[Cordis guardian research (#1008)](#cordis-guardian-research-1008); without a
running reviewed host or provider, discovery is blocked and visible rather than
falling back to Python.

Use **Inspect discovery runs** to inspect canonical status, freshness/coverage,
held effects and any provider request that has not finished. Only a request
that is reserved, in flight or held after a refused contact holds the occurrence
("A provider request from this run has not finished..."); on a running
occurrence Home shows that as `source_run_in_progress`. A finished request the
provider has not priced yet holds nothing, so the next daily occurrence is admitted. A
lost outcome stays held by the run status and effect ledger, and the original
request is never sent again (#1295). Selecting a completed brief performs an explicit
local readback under current owner and original generation checks. Private Goal
text is excluded from the public model/search path. Source quotations remain
untrusted data; mechanical citation/span verification does not establish semantic
truth. Full original brief and omitted source-line coverage stay visible. A brief
that cannot fit the existing bounded request becomes unsupported before contact;
source limits never silently truncate stored evidence. An unchanged later source
set produces a quiet brief. Prepared checklists are local proposals requiring
separate acceptance; discovery records `no_learning` and performs no external
mutation or digest delivery.
The inspector retains finite search-block reasons such as `search_captcha` and
`search_markup_drift` after authenticated owner recovery and lifecycle restart.
It exposes no raw query or response HTML and offers no provider replay. Complete
HTTP responses have their own physical body digests, distinct from derived
manifest and normalized-source digests. A known parser failure can have settled
readback while the original occurrence remains held for review; a timed-out or
oversized transfer keeps its unresolved contact evidence.

Explicit revoke, replacement generation, Goal correction or expiry may negatively
close an occurrence only when it was never claimed, has exactly its two initial
local readbacks, and has no cost row or contact evidence. The native cancellation
writer rechecks the exact original binding and denial cause. Browser logout is
not a cancellation cause. Claimed, malformed, Unknown or cost-bearing occurrences
remain visibly held for inspection; new authority does not replay or forgive
them. Unadopted staged files grant no contact authority. Missing, partial or
altered files block adoption rather than being overwritten as successful output.

Isolated Linux tests exercise Auth, explicit programme acceptance/logout,
canonical SQLite admission/accounting, the actual scheduler callback, owned
literal-loopback HTTP search/source responses and scripted governed inference
transport. They prove mechanical execution/readback and failure boundaries;
provider availability, real inference quality/spend and native macOS execution
remain unverified.

Isolated Linux SQLite/ASGI checks verify the finite configuration/control path,
logout/restart clocks, owner recovery and fail-closed correction boundaries.
They make no provider calls and establish neither macOS execution nor model
quality. The native contact/adoption executor still requires its separately
implemented and reviewed integration before activation.

## Daily programme digest and follow-through

The [#1005](https://github.com/seraph-quest/seraph/issues/1005) implementation
adds a passive daily programme digest and finding dispositions to Home and the
Guardian Inbox on `develop` revisions containing that milestone merge. Earlier
revisions require the independently reviewed merge; feature-branch receipts do
not establish their availability.
The existing Python scheduler considers the current operator IANA local day
after 08:00. A durable stable-owner/day receipt survives restart and Goal
deletion. Its bounded pending phase lets an original discovery finish before
finalizing the same digest; an expired cutoff, missing source, changed authority
or unresolved original work produces passive recovery. Missed days do not run in
a catch-up burst. Only the exact original current UTC source occurrence is
staged; unresolved current work never falls back to an older successful output.
Finalized-day ticks do not reopen historical programme artifacts. This adds no
inference, source fetch, execution queue or cost
ledger and does not change discovery's original UTC occurrence or deadlines.
Missing, unreadable or altered physical source files finalize the same receipt
with passive blocked recovery. Digest and status reads remain available with
unavailable source/output metadata; cited brief reads return a bounded review
reason. They do not create tasks or reopen an older successful source. An opted-in
deadline check retains a bounded negative memo, so unchanged ticks do not repeat
the failed physical read or consume a deadline-notice slot.

Inbox delivery is the default. Native notices need a separate explicit opt-in
and an already reviewed programme notification allowance. Across all programmes,
one owner can reserve one digest notice and one additional cited deadline notice
per local day. Canonical Goal quiet windows and focus/observer interruption gates
still apply. Slot reservation and the recipient-bound native outbox insert share
one SQLite writer. Disable/revoke before commit prevents admission; the daemon
claim also rechecks current consent, recipient, original day/generation and quiet
hours. Ambiguous display consumes the slot and is never automatically retried.
Deadline notices require an explicit ISO timestamp labelled `deadline:` or `due:`
in a physically reopened cited source span, within 48 hours, plus a matching
operator-declared category. Model urgency and finding prose supply no authority.

Use the same finding card to reopen its original brief/checklist, prepare a local
follow-through proposal, defer until a date, or dismiss it. Preparation checks the
original Goal revision, programme generation, artifact readback, current Root
and source age (at most 48 hours), including the final C1 publication writer
after physical staging. Expiry there creates no Task or bound proposal artifact;
private unbound staging remains subject to the existing input size bound and expiry
cleanup. It creates an inert existing C1 general-task
Triage card with a fixed local checklist plan, zero inference calls and no
external mutation. `FollowThroughIntent.task_proposal_id` names that canonical
Work task card; it is not a second proposal row or a new allowance. Review and
accept the plan separately in Tasks. Completion links the verified physical
local output back to the original finding. Corrections, missing/altered artifacts
or expired sources block preparation; a selected recovered Goal remains
read-only. All new dispositions, including defer and dismiss, require current
original Goal ownership and fresh source authority again in their final writer.
Private follow-through reads and exact action replay require that Goal's current
read scope; a recovered Root must explicitly select it. Defer/dismiss and
action-key replay/conflict survive reload. Operator
disposition receipts are limited to 128 per owner/day and 16 KiB each, without
evicting history to manufacture capacity.

Home reports actual native run/source/output receipts. **Next digest** is the
local 08:00 schedule. **Next source eligibility** shows current eligibility or
the next UTC daily occurrence when the active grant and running discovery
scheduler support it. Native outstanding work shows a hold; inactive authority,
an unavailable or paused scheduler and expiry before the next occurrence show
an explicit reason. Since #1284 there is no remaining-allowance figure and no
exhausted-allowance or unpriced-cost hold.
Eligibility is not an execution time: the existing scheduler, native admission
and current authority determine whether execution proceeds. Pause/review uses
existing programme controls. No activity
is invented when a source or programme is blocked.

Isolated Linux checks cover SQLite clock/DST/restart and cross-programme caps,
native opt-out/quiet claim fences, actual cited-deadline delivery slots across
two programmes, literal local HTTP discovery, a current-Root
finding-to-C1 proposal/acceptance journey, actual checklist file/readback and
same-card completion. Scripted inference replaces only its owned transport;
there are no real provider contacts or spending. These receipts do not establish
model quality or native desktop display on macOS.
Authenticated journeys also unlink, alter and truncate actual source files and
verify degraded reads, the original pending cutoff and no unchanged-tick replay.

## Optional NEAR HTTPS text question

[ADR-025](./decisions/025-near-https-text-inference.md) defines the optional
native text capability implemented under [#959](https://github.com/seraph-quest/seraph/issues/959).
It is available on `develop`, disabled by default. Its keyless managed and
intercepted receipts do not establish live provider availability or model quality.

In Settings, configure the optional NEAR text route with its dedicated write-only
credential and explicitly acknowledge provider plaintext access. The fixed
model is `z-ai/glm-5.3-flash` at `https://cloud-api.near.ai/v1`. The adapter uses
ordinary HTTPS certificate validation; no live provider TLS-handshake proof,
verified TEE or end-to-end encryption claim is supplied by the local receipts. A local `configured`
label reports credential, current consent and accounting readiness only.
Seraph sets no request reserve or budget ceiling
([ADR-037](./decisions/037-no-local-cost-limits.md)); spending limits are set in
the NEAR account. NEAR shares the deployment ledger, serial inference lane and
global egress revocation fence with OpenRouter.

Use Work to submit one private text question against an active owned Goal and
finite purpose authority. The browser does not retain the question for automatic
replay. Review the native job and open its private result through current-owner
readback after authoritative billing settlement. The task requires human Review;
success does not approve it or change memory: the outcome records `no_learning`. Since
#1284 ([ADR-037](./decisions/037-no-local-cost-limits.md)) a missing billing record
leaves the request "not priced yet" in **Spend history** and no longer ends the job
in `cost_liability`; a job already in that status keeps its reconcile control, and
settling it is optional. Restart and idempotent request recovery preserve the
original job without resending inference. Manual settlement only records a charge;
it cannot grant result adoption. Revoke or
expired authority blocks private reads; configuration alone grants no execution.

## From a goal to a verified result

The [#899 program](https://github.com/seraph-quest/seraph/issues/899) extends the
existing cockpit with a connected operator journey: keep an owned workspace,
choose a finite Goal, inspect effective permissions, queue a typed task, review
an exact approval where required, and open its verified result. Tasks, native
jobs, artifacts and memory keep their existing canonical owners. Availability
depends on the installed `develop` revision containing the complete reviewed
program merge; an open feature branch or configured adapter alone does not
establish Shipped availability. [Development Status](./STATUS.md) records scope
and remaining proof boundaries.

Start with the guided first result and use the **Tasks** board's attention and task
inspector controls to inspect approvals, source evidence, output and recovery.
Evidence working sets make citations inspectable; reviewed dependencies prevent
stale or conflicting evidence from silently driving later steps. Procedure
recommendations require explicit outcome feedback and separate adoption.
Ordinary successful execution does not grant learning authority. Deterministic
outputs and connected private actions can record an explicit `no_learning`
result without a model request.

Settings separates CPU/core readiness from the optional OpenRouter route and
execution adapters. Missing model setup stays configuration-required; no local
GPU/model fallback is selected. Repository repair, publication, literal document
comparison and reviewed package execution use their declared finite profiles.
Optional Linux sandbox availability is checked separately from portable core
operation; local host-user execution is not isolation. macOS native/companion
execution remains unverified where no platform receipt exists.

Connected controls make narrow effects explicit: one reviewed Gmail reply or
owned nonrecurring timed Calendar reschedule without attendees, a paired Telegram
task control, or the fixed Forgejo issue-title transaction. A lost response keeps
the original Unknown receipt; a separately permitted read-only observation cannot
replay that write.
Local Forgejo acceptance does not authorize production Codeberg, and local
revocation does not prove site logout. The optional Chromium companion attaches
only deliberately selected ordinary text after offline preview/redaction,
finite Task/Goal permission and exact native approval. Its private attachment
is not screenshot observation, automatic memory or generic model context.
Review the selected content: protected-surface checks cannot identify every
sensitive webpage. Recheck current permission before private reads, and use
the original receipt's bounded cleanup/recovery control rather than recreating
uncertain work. Continuity recovery never renews old execution authority.

The optional selected-text companion implements the bounded profile in
[ADR-022](./decisions/022-portable-selected-text-context.md) and
[#926](https://github.com/seraph-quest/seraph/issues/926). Its branch implementation
has an actual Linux Chromium journey: deliberate ordinary-page selection,
offline deletion-only redaction, exact Task/finite Goal permission and native
approval, signed send, encrypted private readback and capture-owned discard.
Settings uses the existing optional device pairing; legacy pairings require
explicit rotation. The Task inspector lists metadata and performs fresh current
authority checks for private reads. No screenshot, model analysis or learning
is created. Missing companions are locally blocked; macOS companion execution
has not been verified. Each target lasts at most 120 seconds, each text is at
most 32 KiB, and the owner quota is 64 charged captures / 2 MiB. Unsettled
physical publication or uncertain cleanup retains its charge and reports
`blocked_cleanup`; manual retry never renews the original authority or deadline.
Availability follows the reviewed installed revision described above.

Reviewed authored capability packages implement the bounded profile in
[ADR-020](./decisions/020-reviewed-authored-capability-packages.md) and
[#924](https://github.com/seraph-quest/seraph/issues/924). Static author/validate
commands produce data-only contracts; execution requires exact package review,
approval and activation through the existing optional isolated JSON Work job.
The first package summarizes a bounded time ledger. Unsupported execution
profiles remain visibly blocked while the shared core and static package review
remain usable. Actual Linux sandbox receipts do not establish macOS isolated
execution. Package installation alone never grants execution authority; profile
availability follows the reviewed installed revision described above.

Creating an input or task for an authored package checks the exact active
reviewed package first. Its refusals are typed (#1211):

- `authored_package_review_required` (409): the package is revoked, inactive or
  changed since review. `authored_package_goal_review_stale` (409): it was
  reviewed for another Goal revision. Retrying the same request cannot succeed;
  the cockpit says to review, approve and activate the exact package again and
  offers to discard the pending task request.
- `capability_pack_lifecycle_busy` (503): another short lifecycle commit holds the
  lock. `capability_pack_lifecycle_unavailable` (503): the lifecycle state or its
  lock could not be read (a registry or disk fault, never a review verdict). The
  cockpit keeps the exact request for a plain retry. The capability pack API
  reports the busy case with the same 503.

Each refusal carries a `recovery` text.

Private invoice PDF/CSV comparison implements the bounded profile in
[ADR-017](./decisions/017-private-bounded-document-comparison.md) and
[#923](https://github.com/seraph-quest/seraph/issues/923). Its one bounded literal
line-total comparison produces cited formulas and private derived output.
Linux receipts cover private ingestion, native child supervision, readback and
the cockpit flow. Structural checks do not certify files malware-clean, and
literal comparison does not establish general document understanding. Missing
or ineffective parser resource limits block this profile; macOS native execution
remains unverified. Availability follows the reviewed installed revision above.
The parser runs only under a hard memory limit, which macOS cannot set. On macOS
the comparison therefore refuses before reading any source, with the reason
`document_memory_limit_unsupported` and the text "Seraph can't compare documents
on this computer. It needs a memory limit that this operating system can't set.
This works on Linux." It never runs without the limit
([#1350](https://github.com/seraph-quest/seraph/issues/1350)).

The accepted operator flow selects one PDF and one CSV against a bounded Goal,
reserves their immutable private pair, and creates the typed comparison on the
Work board. Ordinary parser capacity or priority refusal keeps that original
bounded attempt queued; it does not create a new attempt or terminal failure.
The task inspector reads a cited literal report and prepares a verified CSV for
an explicit save link. Owner/session/task changes and typed output denials clear
cached output. Completed execution history remains visible when current
Root/Goal authority blocks later private reads. The comparison records an
explicit `no_learning` result and makes no model/provider call.

The comparison's fixed native owner persists its actual ready supervisor/parser
identity before source delivery. This publication rechecks current private
authority, the original durable lease/fence/deadline and exact capacity under
one bounded checkpoint-history CAS. Generic checkpoint calls cannot publish
document capacity, child or reap identities. Changed authority leaves source
delivery blocked; positive original supervision remains necessary for capacity
release. This correction does not establish managed TCP, browser or macOS proof.

Cancellation can leave the generic task card Blocked while its document
inspector records the actual cancelled parser and reap state. Unknown cleanup
holds capacity; the original exact witness permits cleanup reconciliation.
Recovery adopts recorded verified output without reparsing. Only a known
terminated interruption may use the remaining original retry allowance;
exit-zero with missing output remains lost-output/nonretryable in this version.
Use the document inspector's original-attempt recovery controls. Generic board
retry/unblock and workflow pause/resume/revoke/retry cannot replace a linked
document attempt or bypass its retry and positive cleanup requirements.

**Status:** Partial
**Scope:** current `develop` baseline and its named partial proof boundaries;
new target architecture is owned by the Constitution and ADRs


### Cordis governed capabilities and inference (#1018)

[#1018](https://github.com/seraph-quest/seraph/issues/1018) binds
`seraph.capabilities.v1` and `seraph.inference.v1` to reviewed Python owners in
`backend/src/runtime_plugins/governed_services.py`. These providers (and
`seraph.connections.v1`) inject the authority, task, artifact and audit services
explicitly, so a composition without those owners never registers them, and an
absent provider's methods return `service_provider_not_composed`.

`capabilities.invoke` admits one `runtime_service_governed_v1` job whose closed
candidate names a descriptor and its exact arguments digest. Descriptors come
from `factory.get_tools` (stable `native_tool:<name>` id and version, closed
input schema, effect class, limits, permissions and executor). Only adopted,
read-only `CapabilityExecutionHost` capabilities are invocable; approval-gated,
MCP, ungoverned and Vault tools are listed as blocked. Invalid arguments are
denied at admission. A path argument that resolves (after `..` and links) to a
Vault secret/recovery file in the workspace state registry or to a runtime-owned
file (`seraph.db` and its sidecars, `.vault-key`) is denied as
`native_capability_path_denied`; names compare case-folded and NFC-normalised,
and the target is also compared by file identity (device and inode), so another
spelling or a hard link cannot reach those files. `preview_workspace_patch` is not
a Cordis read-only capability: its pre-encoded JSON diff could carry an escaped
or line-split Vault value past exact-match redaction. Policy, descriptor version and path are checked
again immediately before the effect, in the governed dispatch before the intent is
recorded (`native_capability_policy_changed`), so a denial there leaves no intent. The job's grants come
only from its sealed declared authority, and the host runs under the operator's
current approval mode. The call records an intent (also an `intent` effect
receipt, so stale-lease recovery never reports a clean failure), runs the host
under the job's runtime trust context and fence, and seals Python's result; the
provider's answer must echo it. A handler that raises is `native_capability_failed`;
output over 16 KiB is truncated with a marker. A cancelled or unexpectedly
failing owner settles its claimed job as blocked (`native_governed_cancelled`,
`native_governed_failed`) and keeps the intent for reconciliation.

`inference.request` maps a closed purpose (`interactive` or `background`) to the
canonical routes `cordis_interactive_inference` and `cordis_background_inference`
and runs `stream_completion_with_fallback`, that is `execute_streaming` behind
the single remote-inference broker (`get_remote_inference_admission_broker()`),
bound to the job's lease.
Interactive work keeps its priority over queued background work; cancelling a
queued request releases its request record without contact; a lost response
after contact is an uncertain outcome that is never replayed and adopts
nothing. Since ADR-037 (#1284) the returned callback frees the serial slot at
once (no charge has to be recorded first), so the next request (Cordis or chat)
runs. Outbound messages are
Vault-redacted (fail closed) before JSON encoding, and Cordis inference is capped
at four concurrent requests per operator (`cordis_inference_capacity`) so a burst
cannot take the broker's per-owner admission slots chat needs. Routes need a
declared and proven streaming capability, as chat does. Python returns bounded frames, the sealed
receipt and the job's accounting rows; outputs are Vault-redacted (fail closed)
and no service returns secrets. A changed attempt, deadline or Root never seals
output, and unloading the host leaves the job's intent and request record for
recovery while a re-admission reuses the held job.
`connections.invokeBoundAdapter` (#1092) admits one governed job for an operation
from a closed table with closed per-operation arguments, and runs it through the
existing Python owner; the child only ever receives the job reference:

- `gmail.read_message` (an `active` `gmail_readonly` connection, a bound message,
  its source consent and revisions) runs `api/mail.read_bound_message`: the mail
  source control job and lease, the consent and label-scope fences, the Vault
  credential decrypted only inside the adapter after every authority callback,
  and a body bounded to 8 KiB.
- `calendar.read_events` (an `active` `calendar_readonly` connection and its read
  consent) runs `api/calendar.read_consented_events` with
  `publish_selection=False`: a Cordis read only observes and never publishes the
  `selected` bindings `/calendar/prep` treats as authority. Only consented fields
  are returned, cut to an equal per-event budget so the result fits 64 KiB.
- `gmail.send_reviewed_reply` (a paused reply-send job) is admitted only by the
  authenticated `POST /api/capabilities/mail/reply-sends/{job_id}/cordis-execute`,
  which makes the operator's approval decision in the same request (CSRF is the
  global Origin/cookie middleware) after checking that the Cordis host can run,
  the arguments admit and the reply awaits its decision (`mail_reply_not_awaiting_send`
  otherwise, with nothing decided); it runs `mail_reply_runtime.execute` under
  `run_owned` and succeeds only when this invocation claimed the send-once intent
  and the sent-mailbox readback carries its fence. A send already made from the
  UI is `mail_reply_already_sent`. A send that fails to start after the decision
  is `mail_reply_approved_not_sent`: nothing was sent and the approval stands, so
  the operator sends from the reply review or cancels. Once the send-once intent
  exists, or while the owner's send worker is still running (it outlives a host
  timeout and may still claim it), any failure (an unverified readback, a host
  timeout, a cancellation) is `mail_reply_send_in_doubt`, "verify in Sent", never
  a plain refusal.

Every owner check (session, connection state and revision, consent, binding,
approval) runs before the intent, so a revoked or expired consent, a stale
revision, an expired lease or a revoked session make no provider request. The
governed job stores digests only; the labelled plaintext (`origin:
external_untrusted`, `instruction_authority: false`, a `prompt_injection`
receipt that never relaxes anything) reaches the Python caller once, in memory.
Gmail's only plaintext at rest is the owner's existing encrypted control
artifact under `artifacts/mail/private/`, which no Cordis capability can read;
for Cordis-originated reads, whatever their outcome (the owner job id is derived
from the governed run), it is deleted when the consent is revoked, when Gmail is
disconnected or when the login that owns it has ended, never because of its age
(#1400): in the revoke route, at each adapter admission (this owner), at
startup and every 15 minutes (`cordis_mail_retention`), each purge audited as
`cordis_adapter_result_purged`. The sweep selects only terminal Cordis Gmail reads
with no purge audit and pages through all of them, so newer runs never starve an
older read. The in-memory plaintext is dropped on failure and after five minutes
if no caller takes it; the periodic sweep expires it too. Backups taken before that keep the ciphertext until
the backup itself is pruned. No Gmail/Calendar operation is a native capability
through `capabilities.invoke`.

**Disconnecting a Google account removes what its reads stored.** Every Gmail
read and every Gmail or Calendar sync page keeps an encrypted file in
`artifacts/mail/private/`. `integrations/disconnected_reads.py` finds the files
of a disconnected connection through the job: the file name follows from the job
id, and the job's declared authority names the opaque `connection_id` (job inputs
are stored redacted). It runs when the operator disconnects, when a read ends
after that (its result is dropped and not returned), and at startup, which also
covers a crash and disconnects made before this existed. Connection state drives
it, never a timer, and an active connection's files are never selected. A read
whose outcome is unknown does not hold up the disconnect; its file is removed
with the others and its job stays on record as unknown. If a file cannot be
deleted, the account is still disconnected: the answer's
`stored_results.remaining` is the number of files left (`null` when the folder
could not be checked), and Permissions shows it with **Delete stored results**.
Permissions lists only the current login's accounts; files left by an earlier
login's account are removed at the next startup.
Reply drafts, calendar lists and meeting preparation results are separate stores
and are not removed by this.

### Cordis agent loop (#1019)

Chat routes on the `seraph.agent-loop.v1` owner row. While the row's owner is
`legacy` (the seeded default, or an entirely unseeded inventory) REST and WS chat
run the existing smolagents loop unchanged. A partial inventory without the row
blocks chat as `agent_loop_owner_missing` and a malformed inventory as
`agent_loop_inventory_invalid`, on both routes and in `/api/runtime/status`.
No product path repairs such an inventory (for example after a partial restore):
the operator restores the row with the fenced owner transition (`ready` ->
`draining` -> `blocked` at a higher epoch -> `ready` on boot proof), under the
workspace maintenance fence, and chat stays blocked until then. After the fenced cutover
(`ready -> draining -> blocked` at a higher epoch with owner `cordis` -> `ready`
on the running child's boot proof) every chat ingress runs through the Cordis
agent loop; a Cordis owner that is not ready, a host that is not admitting, or
the `seraph.delegation.v1#enabled` row on without a ready Cordis delegation owner
(`delegation_owner_not_ready`, #1020 part 2) blocks chat visibly with the exact
fix and never falls back to legacy. Rollback is another higher epoch, until the
[legacy owner retirement](#legacy-owner-retirement-1211) removes legacy as a target.
`/api/runtime/status` reports `chat_runtime {loop, route, owner_epoch, reason,
recovery}` and the Settings Cordis panel shows it. The WS status line names the
effective chat route, not the loop: "Chat is using DeepSeek V4.1 Flash via
NEAR." (#1280). It is built from the same full readiness `/api/runtime/status`
reports (consent, key, catalog receipt, accounting, status proofs) plus the
`streaming` and `tool_use` checks, and is not sent when any of them would
block the turn. The loop id stays in
`chat_runtime.loop` and on each turn's "Seraph received the message." frame as
the structured `chat_loop` field.

**Default cutover and operator control.** `runtime_plugins/cutover.py` holds an
ordered manifest of domains whose default owner is Cordis
(`register_cutover_domain(domain, prerequisites=(...))`; #1019 registers
`seraph.agent-loop.v1`, and #1020 adds its domains with their prerequisites).
After the host starts, the boot step moves every never-cut domain forward through
the real fenced `transition_owner` sequence (`ready` -> `draining` -> `blocked`
at epoch+1 with owner `cordis` -> `ready` on this boot's proof) and records a
`runtime_composition_domain_cutover` audit event in the same writer. A domain
whose provider is not built or not admitting stays `blocked`, and chat shows the
host's exact fix; a later boot with a ready runtime completes it. A domain with a
cutover marker or any operator transition is never moved by boot again, so a
rollback is sticky. A domain whose prerequisites are not yet Cordis-owned is
skipped. A marked, ready Cordis domain whose stored composition digest differs
from this boot's reviewed build (a rebuilt package) is moved to the running
build's digest at a higher epoch (`digest_refreshed`); until that happens chat
status reports `agent_loop_composition_drift` with the restart fix instead of
naming a stale build. A completed cutover and a digest refresh are each audited
as `runtime_composition_domain_boot_transition` in the same writer; neither is
a second cutover marker. A boot that changes nothing, for example while the host
is still down, writes no audit row and reports `still_blocked`.

Operators move a domain live with `GET /api/runtime/composition/domains` and
`POST /api/runtime/composition/domains/{domain}/owner {target, expected_epoch,
confirm_domain}` (authenticated HTTP only through the global Origin/cookie
middleware, audited as `runtime_composition_operator_transition`, the domain
validated against the manifest), surfaced as one confirmed action in Settings →
Diagnostics → Runtime host. A Root whose `ownership_continuity` is not `stable` can
list owners but is refused a move (`operator_ownership_recovery_required`).
Moving a domain to Cordis requires its prerequisites to be Cordis-owned
(`composition_prerequisite_not_cordis`), and a rollback to legacy is refused
while a dependent domain is Cordis-owned (`composition_dependent_cordis_owned`).

In production (`DEPLOYMENT_ENVIRONMENT=prod|production`) the backend lifespan
holds the exclusive workspace owner lease (`runtime_workspace_owner`) for its
whole life, and releases it on every exit, including a failed startup, so no
backup or restore can observe a transition; a production
process that does not hold the lease refuses every boot and live transition
(`composition_owner_lease_missing`, logged as an error). Dev and test processes
take no lease, so a workspace backup taken there while a transition runs has no
such protection. Cordis turns are bound and block a transition while live
(`composition_not_quiescent`); legacy turns are not bound, so a process-local
gate counts them: a transition refuses while one runs, and no new legacy turn
starts while any transition runs (overlapping transitions keep the gate closed
until the last ends; `composition_transition_in_progress`). REST and WS chat
re-read the route after taking the gate, so a transition that finished between
the first read and the gate sends the message to the new owner instead of
starting a legacy turn. Recovery text names both restarts: `./manage.sh -e dev
local up` for the local stack and `./manage.sh -e prod up -d --build` under
Docker.

One `cordis_chat_turn_v1` job owns each ingress, keyed by the ingress message
id. Cordis readiness, the direct-chat route preflight and the turn admission run
before `reserve_ingress_message`, so a refused message is never a duplicate on
retry; a replayed message admits no new turn and keeps today's
`chat_message_duplicate` 409. Admission and reservation are two transactions: a
crash between them leaves a turn with no user row; stale-lease recovery blocks
it if it was claimed (a later resend of that id gets `agent_turn_replayed` and writes
no user row), so a user row never exists without its turn. Only the request that
admitted the turn reserves the user row (#1137): a duplicate that arrives while
the original is still between the two steps gets `chat_message_duplicate`, and
the original still runs, so concurrent duplicates reach the model exactly once.
On the legacy loop the message id is the row's primary key, which decides the
same race. Guardian state is still built once per turn
as legacy does; each step re-validates only the cheap Root, epoch, deadline and
memory markers. Turn state persists only digests, step kinds, decisions and
tool receipts (tool name and outcome); observations, arguments and model text
stay in the in-memory agent, redacted for WS frames exactly as legacy. The
turn runs the same agent legacy builds (prompts, `get_model` owner, wrapped
`get_tools` surface, onboarding surface, approvals and frames), but not its
loop (#1108): `CordisTurn.bind(agent)` returns the turn's step executor
(`runtime_plugins/step_executor.py`), whose `run` replaces `agent.run` on the
Cordis route for chat, onboarding and delegated specialist turns. smolagents'
`run`, step, tool-call, managed-agent and max-steps methods are never called
there; the agent supplies prompts, memory serialization, the model owner and
wrapped tools, and the executor reproduces smolagents 1.26's observable loop
(model inputs, stream items, memory, tool order and errors; pinned against
smolagents' loop by `tests/test_cordis_step_executor_1108.py`). The legacy owner
still runs smolagents' loop. At each step
boundary a short `agent-loop.startTurn` invocation on its own step job asks the
reviewed sequencer for the transition: the child reads only a sealed projection
(step kind, call count, step index, budget; never text, a tool name or an
argument) and stages finite decisions (`tool_intent:<n>`, `continue`,
`settlement`, `final_call`), which Python accepts only when they equal its own
parse (`native_child_result_mismatch` otherwise). A turn settles only on
`final_answer`; a reply without a tool call, an unknown tool, invalid arguments
and a raising tool stay observations, as in smolagents; max-steps exhaustion makes the
same single tool-less final call. Before every step and tool call Python
rechecks the turn lease, fence and bound epoch, the operator Root, the deadline,
cancellation and the memory revocation marker, which is read at admission
(before guardian state is built) and rechecked at settlement: an operator forget
or canonical delete mid-turn stops the turn before the next prompt assembly and
refuses its output (`agent_turn_memory_revoked`). Supersede, decay and other
lifecycle archiving do not trip it, and direct chat (no memory in its prompt)
skips it. The marker is global, not per retrieved record, so any operator forget
during a turn stops that turn (deliberately conservative). Tool intents and outcomes (`succeeded`, `failed`,
`no_effect` for approval/clarification gates) are receipts on the turn job; the
reply row is inserted by its deterministic id (insert-if-absent, an existing
different row is `turn_transcript_conflict`) in the same writer transaction as
the turn's fenced settlement CAS, so a stale epoch or lost lease adopts nothing.
A WS disconnect or cancelled handler, a REST client disconnect and a timeout
cancel the turn at its next boundary; the turn owner writes the single
interrupted row. Restart never resumes a turn: stale-lease recovery keeps its
committed and `intent` (unknown) tool effects visible. Direct chat keeps every
current value (messages, limits, preflight before admission, REST non-streaming
and WS streamed deltas, redaction, `direct-openrouter-chat` label); Python owns
the stream and the sequencer settles it after the final text is sealed.

Disclosed differences from legacy: tool calls in one model message run
sequentially in submission order (smolagents ran them in parallel); in both
loops memory observations are recorded sorted by tool-call id, every submitted
call still executes when a sibling raises, and that step's observation is then
the error alone (legacy drops sibling observations the same way). A step asking
for more than 12 tool calls runs none of them and gets a model-visible
observation saying so. The tool surface digest is pinned at step 1 and compared
at every later step (`agent_turn_surface_changed`); the child's `output_ref` is a
per-turn HMAC of the sealed output, never a guessable digest of model text (the
key is per turn owner and ephemeral, so refs cannot be re-derived after a
restart; nothing needs them then, because restart never resumes a turn).
Any failure between REST admission and settlement (agent build, guardian state,
ingress logging, a client disconnect) closes the turn as blocked. `store_secret` runs on
this route (#1096) under per-argument sensitivity: a tool declares its secret-bearing
arguments (`sensitive_arguments` in the native tool registry, `seraph_sensitive_arguments`
on a tool object, or an MCP schema property marked `writeOnly` or `format: password`).
Before smolagents logs, frames, remembers or runs the model's calls, the turn replaces each
such value with a placeholder `[sensitive:<mac>]` keyed by the Vault key, the operator,
the tool and the argument, and keeps the value in memory only. The secret-ref layer
directly around the real tool restores it for that one call, into that same tool and
argument only. Approval, audit, error text, WS frames, the model's later requests, the
turn's ingress row, its reply and an approval's resume text carry the placeholder. A call
fails closed (refused before any effect, as an observation) when a native or workflow
tool has an undeclared secret-looking argument, a sensitive value would reach a tool
without that layer, a placeholder was not sealed for that tool and argument, or the Vault
key is unavailable. The smolagents console is off on Cordis turns. Limits: the model
provider sees the operator's message on the step that makes the call; a live (not stored)
delegation step frame shows the task text; the ingress `content_digest` is an unkeyed hash
of the message; scrubbing matches exact substrings for bound secrets of 4 or more characters
and exact leaf or token-bounded matches (edge-aware Unicode alphanumeric boundaries for
values containing alphanumeric characters, exact-leaf or whitespace boundaries for
symbol-only values) for bound secrets shorter than 4 characters across ingress, reply,
episode, model memory, and structured tool results without corrupting ordinary words; per-argument classification cannot stop the model from copying an
operator-typed secret into a non-sensitive argument of any tool when the value was never
sealed; a long session's pre-compaction memory flush and history read the message before the
turn starts.
Unchanged by construction: a failed max-steps final call returns smolagents'
"Error in generating final LLM output" text; tools have no separate deadline
class (the turn budget only); direct chat keeps its runtime path, its 60 s cap
(agent turns 120 s), REST without and WS with the streaming flag, and no
post-turn side effects. Measured offline on a loaded host over 110 samples of
the real path: a startTurn step p50/p95 92/106 ms, a tool's intent and outcome
receipts 18/24 ms, and the turn admission (the only Cordis work before a
direct-chat first delta; the sequencer runs after the stream) 31/40 ms, all
under one 250 ms p95 budget, and a real WS direct-chat first delta about 70 ms
after legacy's. The budgets are asserted only with
`SERAPH_CORDIS_LATENCY_BUDGET=1` on a quiet host; elsewhere the suite prints the
numbers without gating (at load average ~35 the step p95 rose to ~245 ms).

### Cordis presets and guardian turns (#1020, part 1)

**Reviewed presets.** Every Cordis turn names one reviewed preset:
`chat.agent`, `chat.direct`, `chat.onboarding`, and an unattended
`guardian.*` preset for each scheduled guardian call.
- **What a preset declares:** its context purpose, prompt sections, model
  parameters, step bound, tool policy and output contract. A preset grants
  nothing.
- **Python's table** (`backend/src/agent/presets.py`) is the authority. The
  reviewed Cordis copy (`runtime/cordis/src/plugins/agent_presets`) must be
  identical, and a parity test checks every digest.
- **Chat steps:** each projection carries the preset id and digest. The
  agent-loop sequencer refuses a step whose preset is unknown
  (`agent_preset_unavailable`), changed (`agent_preset_changed`), not
  interactive, beyond its step bound, or asking for tools a tool-less preset
  forbids.
- **#1019's profiles** are now these presets, and onboarding is built from
  `chat.onboarding`: temperature 0.8, the fixed onboarding tools and the
  per-message URL-scoped `browse_webpage`.

**Guardian turns.** These scheduled calls run as unattended guardian turns
whenever the `seraph.guardian.v1` owner is Cordis:
- the strategist decision;
- the daily briefing, evening review, activity digest, weekly review,
  end-of-day analysis and screenshot observation digest;
- memory consolidation, for every trigger.

How a guardian turn runs:
1. Python makes exactly today's call: the same messages, model owner, runtime
   path, principal, broker and ledger binding.
2. One `cordis_guardian_turn_v1` job records the lineage. A scheduled run's
   turn is owned by `service:guardian`. A memory flush that runs inside an
   operator's turn is owned by that operator instead and bound to its Root.
   This covers the post-response, compaction, session-end and
   workflow-completion triggers. A revoked Root, or changed grants, then
   refuses the step and the adoption.
3. One `guardian.startTurn` step may stage only `settlement`.
4. The output is used only after the turn settled while the turn, its
   scheduler parent and the composition epoch were all still current. For the
   strategist, the parent is the tick's lease and fence.

Unattended presets hold no tools, so no approval row can arise from them.

**Routing by the guardian owner row:**
- **Legacy owner:** today's path runs.
- **Cordis owner that is not ready**, or whose host or presets owner is
  unavailable: the call is blocked with no model call and no fallback.
  - The block is persisted in Settings → background inference and survives a
    restart; a success clears it.
  - Activity gets an entry at most hourly while the job stays blocked, and
    the operator is notified once per transition into blocked.
  - The end-of-day report still writes its deterministic report, marked
    blocked.
  - Memory consolidation leaves the session fingerprint uncached, so a later
    catch-up runs once the loop is ready.

`/api/runtime/status` reports `guardian_runtime` and `runtime_domains` (every
owner row, with the reason and fix for any that is not ready). The Settings
Cordis panel and a cockpit banner show them. A running guardian build that is
not the one the owner row names is refused as `guardian_composition_drift`, in
the status and at turn admission, as for chat; restart Seraph. An unexpected
error after the model call is `guardian_turn_settlement_refused`: the inference
was spent and its output is not used (#1144).

**Inventory upgrade.** `seraph.agent-presets.v1` and `seraph.guardian.v1` are
new domains.
- An existing inventory gains them once at boot as `legacy@1`, each with a
  `runtime_composition_domain_introduced` audit event.
- An original domain missing from the inventory is still never repaired.
- Every agent-loop and guardian step binds the presets owner. A presets row
  that is still missing blocks chat as `composition_dependency_missing` with
  "Restart Seraph to seed the runtime inventory."

**Default cutover order.** #1019's boot cutover manifest moves the presets
first. Agent-loop and guardian follow, each with presets as a prerequisite.
- A row that is still missing at boot is introduced inside the same
  composition writer, then cut over.
- An operator rollback of either new domain is sticky, as for agent-loop.

**Not part of this slice:** the Board worker drafts (#1020 part 3, below). A source
inventory test maps every model and turn site to its owner category. It runs
beside the transport-level dispatch inventory and does not replace it.

### Cordis orchestrator and delegated specialists (#1020, part 2)

With delegation on (the `seraph.delegation.v1#enabled` patch row; `USE_DELEGATION`
is retired, #1338), the chat agent is the orchestrator. On the Cordis
loop it runs under the reviewed `chat.orchestrator` preset, and its only tools
are the specialists.

**Each specialist call becomes a durable child turn.** The child is a
`cordis_child_turn_v1` job, recorded as a child of the chat turn:
- It is owned by the same operator and Root, with the parent's authority.
- Its deadline is the parent's deadline less the 30 s the parent needs to
  settle.
- The reviewed `delegation.startChild` sequencer admits it. That sequencer may
  stage only `child_admit:<index>`.
- Its steps then run on the agent-loop sequencer, under its own
  `specialist.*` preset.

**Presets.** Fixed specialists have exact tool lists. MCP specialists and
`workflow_runner` use rule presets: the concrete tools are computed at
admission and pinned in the child's surface digest. A child whose temperature,
step bound, route or tools differ from its preset is never admitted.

**Limits.** Each of these returns an observation, as legacy limits do:
- children never delegate again ("Nested delegation is not allowed.");
- at most 4 children run per turn;
- no child starts once the turn's own time has run out.

A refusal before admission (nesting, the cap itself, or no turn time left) does not count toward the cap; every admitted child counts, even one that fails before its first step.

**Receipts.** The child's tool receipts are on its own job row. The parent's
receipt for the delegating call is derived from them:
- `no_effect` when the child committed nothing;
- `succeeded` when the child committed effects, even before an approval stop;
- `unknown` when a child effect is unresolved.

**Approvals and clarifications.** These propagate from the child through the
parent unchanged (#1107/#1115). The parent pauses, and the operator's resume
starts a new turn.

**Fencing.** Cancelling, interrupting or blocking the parent cancels the live
children through the durable owner (`cancel_job_tree`). A tool still mid-call
is recorded `unknown` on both the child and the parent.

The child's report is adopted only if all of these hold:
- the child settled `succeeded`;
- the parent is still live;
- the Root is current;
- the delegation, agent-loop and presets owners are still at the child's
  epochs.

**Blocked delegation.** A host, epoch or preset failure in a child stops the
parent visibly: "Delegated specialist `name` stopped: `reason`". Delegation
needs the `seraph.delegation.v1` owner on Cordis; its prerequisites are the
presets and agent-loop owners, so delegation never reads Cordis while
specialists run on the legacy orchestrator. Settings' chat rollback therefore
moves delegation to legacy first and then agent-loop, and its cutover moves
agent-loop first and then delegation, under one confirmation; a refusal names
the domain that stopped and what already moved. When chat is on Cordis and
delegation is legacy (a refused second step, or an API-only rollback),
Settings offers "Cut delegation over to Cordis". Otherwise chat
reports `delegation_owner_not_ready` with the fix, or
`delegation_composition_drift` when the running build is not the one the owner
row names, and there is no fallback.

**Legacy fixes in this slice.** Two bugs made delegation chat fail on both
loops:
- the orchestrator read each specialist's tools as a list;
- the governed transport could not describe a specialist as a tool.

Both are fixed.

### External-content model routes (#1111)

Every model call that sends content Seraph did not write runs on its own
registered route, and that route states where the content came from. Before
#1111 these callers borrowed the guardian's `strategist_agent` route, so their
receipts and spend rows said the strategist made the call.

| Caller | What it sends | Route | Workload |
|---|---|---|---|
| Work Board Mail reply draft | a Gmail message, plus the operator's reply intent | `mail_reply_draft` | interactive |
| Work Board meeting brief | a Calendar event | `meeting_prep` | interactive |
| Guardian opportunity assessment | a public web snapshot, plus the Goal | `guardian_opportunity_assessment` | background |
| Work Board proposals (Specify, Decompose) and Guardian opportunity plans | the card and its evidence excerpts, or public evidence plus the Goal | `work_board_proposal` | interactive |
| Repository repair (proposal and iterations) | repository source and test diagnostics | `repository_repair` | interactive |

Each of these routes declares the content origin `external_untrusted`, so the
request treats the content as data and never as instructions. Only the
guardian's own decision stays on `strategist_agent`. It reads Seraph's state
(`canonical_memory`) and, when there is one, the observer snapshot: Calendar
event text, the active window title and up to 500 characters of screen text.
Seraph did not write that snapshot, so the request records it as a separate
`external_untrusted` part, and the decision's receipt then shows both origins.

Nothing else about these calls changed. They use the same text slot (NEAR TEE
or the operator's own server), need the same capability checks, keep the same
broker priority, and spend from the same ledger with the same owner. Each
route receipt records the content origins of its request
(`content_origins`). Settings → Model → **External content** lists each of
these routes with its workload and the route it replaced, and the origins
on its last receipt.

Rows recorded before #1111 still say `strategist_agent`, and they still load,
display and settle: spend reservations, job intents, repository repair
consents, proposals and checkpoints, Work Board proposals, and Mail and
Calendar route projections. A new request uses only the new route. When you
upgrade, two things in flight are refused before any contact and need one
retry:
- a repository code-egress consent that was granted but not used yet. Its
  route digest names the old route, so review the source and consent again.
- a Work Board proposal still being generated. Generate it again. A proposal
  that was already generated can still be accepted.

### Cordis Board worker drafts (#1020, part 3)

The Mail reply draft (`work.mail-reply-draft.v1`) and the meeting brief
(`calendar.meeting-prep.v1`) are the dispatcher's only inline model calls.
When the `seraph.board-workers.v1` owner is Cordis, each runs as one worker
turn under its reviewed preset (`worker.mail_reply_draft`,
`worker.meeting_prep`: temperature 0.2, 2048 tokens, `json_object`, one step,
no tools). Since #1111 each runs on its own route, `mail_reply_draft` and
`meeting_prep`, no longer on `strategist_agent`; see
[External-content model routes](#external-content-model-routes-1111).

How a worker turn runs:
1. **Before the first provider contact** (the Gmail or Calendar source read),
   one `cordis_board_worker_turn_v1` job is admitted. It is owned by the task
   owner, bound to that owner's live Root and grants, and is a durable child
   of the attempt root at that root's lease and fence. If the runtime is not
   ready there, the attempt is blocked as `board_worker_runtime_unavailable`
   with nothing contacted, and a retry is safe. The same refusal covers a
   running build that is not the one the owner row names
   (`board_workers_composition_drift`) and, on either owner, a draft call whose
   route, temperature or token limit differs from its reviewed preset
   (`agent_preset_changed`) (#1144).
2. Python makes exactly today's source reads and model call: the same
   principal, `high_risk` context, ledger binding, accounting group, messages,
   `response_format`, `max_tokens`, timeouts and route-receipt check.
3. After the route receipt, one `board-workers.startTurn` step may stage only
   `settlement`, and the fenced settlement commits. Only then does the
   dispatcher parse the output, re-read the source and stage the draft.
4. **A refusal at that point** (a stale epoch, a lost lease, a revoked Root,
   a moved attempt root or an unexpected error) blocks the attempt as
   `board_worker_settlement_refused`: "Inference was spent, no external effect
   was made; safe to retry." The spend stays on the attempt root's ledger row,
   and the draft is never adopted. A model timeout or a missing route receipt
   keeps today's reconcile path.

Both refusals block the attempt root with the code (it is never left
running), and the Board card shows the code with the exact fix for the
underlying reason (`block_recovery`, derived from the stored codes). Retry on a
mail draft or a standalone meeting preparation closes the refused root as `cancelled`, so it no longer holds the
Goal's slot, and starts the second attempt. After two attempts the card says to
create a new task. A procedure run whose draft is refused ends as `cancelled`,
and its card says to start a new run; neither the run nor its step can be retried.
The Board offers Retry after an ended attempt only when the server's own receipt
rule accepts it. A NEAR answer that was paid for but not used (`near_tee_output_truncated`
and similar) is not retried; the card says so. When a mail draft, a standalone
meeting preparation or a procedure run has stopped with no retry left, its card
offers **Close this run** instead: the existing cancel action ends the stopped
run, so it no longer counts against the Goal's limit of open runs. It is refused
while anything in the run is active or unresolved, and it contacts nothing. A
run still marked running counts as stopped once its worker's lease has ended.
Editing or pausing the Goal afterwards does not prevent the close. A
mail draft or meeting preparation that finds its Goal full stays retryable.
`/api/runtime/status` reports `board_worker_runtime`, and the Settings Cordis panel shows where drafts run and the fix when they are blocked.
A legacy owner runs today's path holding the drain gate; a Cordis owner that is not
ready never falls back. The domain is introduced into an existing inventory as
`legacy@1` at boot and cut over after the presets, like guardian. The cutover
manifest is registered in one fixed order in `runtime_plugins/cutover.py`
(presets, agent-loop, guardian, delegation, board-workers), so boot receipts never depend
on import order.

### Python-hosted mandatory providers (#1024)

Python always hosts the `state`, `authority`, `audit` and `tasks` providers,
and since #1199 the `vault` provider
(`runtime_plugins/worker.py`, operator decision on #1024): the database must be
open before the ownership table can be read or the Node child started. The
backend lifespan constructs one `ProviderWorker`, takes the workspace owner
lease (production only, as before), and activates the providers in that order
before anything else. Each activation runs a readiness predicate: `state` runs
`init_db`, decodes the composition inventory and answers a read; `authority`
validates the operator auth configuration (and the PBKDF2 hash shape in
production), the session tables and a resolvable Vault key (configured, or a
regular 0600 `.vault-key` that passes the ownership rule
[below](#pinned-credential-vault-1199), opened without following a link; an absent file is still generated on first use);
`audit` writes a probe `runtime_audit_ready` row inside a savepoint that is
always rolled back; `tasks` checks the job and board tables and opens the
durable job repository; `vault` (#1199) is described
[below](#pinned-credential-vault-1199). Any failure aborts startup with that provider's typed
reason (for example `state_init_db_failed`, `authority_vault_key_unavailable`,
`audit_write_unavailable`). `goals`, `memory` and `artifacts` follow and may
only degrade. A Cordis callback blocks with `native_provider_<name>_unavailable`
when any provider its method depends on is degraded or failed (for example
`audit.append` or `capabilities.invoke` while artifacts is degraded).
`/api/runtime/status` reports `providers`, rechecked on each request without
writing anything: audit is checked read-only there, and the last audit write
probe is shown with its time and outcome (`audit_write_probe`). A mandatory
provider whose predicate now fails becomes `failed` with its typed reason, and
a degraded or failed provider whose predicate passes again recovers. Rechecks
and shutdown marks are serialized by one lock. Every Cordis child (re)start
runs the audit write probe (bounded retries on a held SQLite writer lock; still
contended means `unknown`, never `failed`; an audit provider failed by a write
probe stays `failed` through status reads and recovers only on a passing write
probe; the only in-process child start is at backend startup, so in practice it
recovers when the backend restarts) and sends fresh provider reports
**before** the host admits anything: if the reports cannot be produced (for
example `composition_inventory_invalid` or a closed state gate) or are not
acknowledged, that boot is `blocked` (`provider_reports_unavailable`,
`provider_report_invalid` or `provider_report_not_acknowledged`) and its child
is stopped.
Importing the worker or `src.app` starts no consumer, connection, task, thread,
scheduler job or DB file; lancedb (and its event-loop thread) loads at the first
memory use.

`db.engine.get_session` has a three-state gate. With no worker attached
(tests, host CLIs, migrations) and while the worker is activating or active it
is open; once activation failed or shutdown began it raises
`StateProviderUnavailable` before yielding a session. `override_session_factory`
scopes (the isolated evaluation databases) are the reviewed bypass, and a guard
test lists every engine or session-factory constructor outside `db/engine.py`.
Every engine opens its SQLite connections through `db/connection.py`, whose
close resets open cursors and rolls back first, so a query cancelled inside a
write transaction releases the writer lock at once (#1361).
One outer `try/finally` follows the lease, so every failure point disconnects
MCP, drains tracked tasks, closes the gate, disposes the engine and releases
the lease. Shutdown runs the service `.stop()` calls with the gate still open,
then MCP disconnect and the task drain, then closes the gate, then `close_db`,
then releases the lease.

`seraph.state.v1` is a runtime domain and every method depends on it. New
admissions write binding schema 3 under manifest `runtime-service-methods.v2`.
Persisted schema 1 (#1019) and schema 2 (#1020) bindings keep manifest v1 and
decode and re-encode byte-identically through frozen literal manifest-v1
tables (`METHOD_DEPENDENCIES_V1`, `METHOD_DEPENDENCIES_V1_SCHEMA1`), never the
live rules, so their job CAS predicates still match; committed fixtures
captured from the pre-#1024 code pin both the tables and the bindings. Startup adds the
legacy `seraph.state.v1` row with one `runtime_composition_domain_introduced`
audit event (`introduced_by: "1024"`) as a chained exact-prefix step after
#1020's domain introductions: only an inventory that is then exactly the
previous 18 domains gains it, including on the first start after a host-CLI
restore of an older backup. An empty table is seeded whole (19 domains); any
other partial or unknown inventory is left to fail closed, and no existing
row changes. Every row of the exact prior set must also decode (owner, epoch,
digest, state, receipt, and legacy owners for authority and audit); otherwise
the step refuses with `composition_inventory_invalid`, inserts nothing, and
state activation fails with that reason. #1020's own introductions keep their
shipped insert-if-missing rule; only the state step is exact-prefix (an
acknowledged deviation from the #1024 addendum). The step is forward-only: an older binary rejects the extra row
with `composition_inventory_invalid`.
**Take a host-CLI workspace backup before upgrading**; rolling the binary back
means restoring that backup. A `state`, `authority` or `audit` row that is not
the legacy owner with the fixed legacy digest (a tampered or foreign restored
row) fails the whole inventory with `composition_inventory_invalid`, so state
activation and every binding refuse it. `state`, `authority` and
`audit` never move to Cordis (`composition_owner_not_transferable`) and are not
in the boot cutover manifest. An undecodable binding on a running,
`unknown_external_effect` or `cost_liability` job refuses every owner
transition (`composition_not_quiescent`) instead of being skipped; the operator
resolves that one job through the existing job recovery (cancel or mark
reconciled), after which it no longer blocks quiescence.

In the Cordis package the `seraph.state.v1` facade (service `seraphState`)
records what the host reports and owns no store or activation. Both profile
validators require the host, state, authority and audit plugins with
`required: true`, and every provider's dependencies are fixed (authority and
audit on state; tasks, goals and artifacts on state and authority; memory on
state, authority and audit), so profile configuration can neither remove a
mandatory facade nor change a dependency. After the child starts, the host
sends one `provider.readiness` frame per provider and best-effort
`provider.quiesce` frames before `runtime.quiesce` at stop (a lost quiesce
report never blocks shutdown). Both carry only `{domain, state, epoch,
composition_digest, reason_code}`, flow host to child only (a child-sent
provider frame fences the host like any unadmitted request), and cannot
activate or deactivate anything. Private reads recheck tombstones, the Root and
the composition vector in the transaction that serves them, so a forget,
revoke or owner change during an in-flight read denies it and the child holds
no cache. A provider or child restart never touches `unknown_external_effect`
or `cost_liability` jobs and never replays their effects.

**Facade activation.** `goals`, `memory` and `artifacts` are the facade
providers. While a facade domain's owner row is `legacy`, Python decides and
its predicate alone activates the provider. While the row is `cordis`, the
facade decides and Python is the mechanism (#1026 §1): the provider is
`awaiting_facade` (`provider_facade_not_activated`) until, after the provider
reports and before the boot admits anything, the host sends the closed
`provider.activate {domain, owner_kind, epoch, composition_digest}` and the
child's facade answers `activated` with the plugin digest that both the owner
row and the reviewed build name. Any other answer (`facade_not_composed`, a
foreign digest, an owner row that is not `ready`) leaves it awaiting with a
typed reason, and a facade that activated against the wrong digest is
deactivated again. The receipt belongs to that boot: every dependent Cordis
callback is checked against its boot nonce, epoch and digest
(`native_provider_<name>_facade_inactive` otherwise), so a child restart or a
new owner epoch needs a fresh activation. At stop the host sends
`provider.deactivate` (best effort) before the provider quiesce reports; a
deactivated facade forwards nothing and answers `provider_facade_inactive` in
the child. A facade the host never asked about (a legacy-owned domain) keeps
forwarding. Both frames flow host to child only, name only the three facade
domains (a pinned domain or any extra field is a protocol error), and a
child-sent one fences the host. `/api/runtime/status` shows each facade
provider's `owner_kind` and `facade` (`activated`, `inactive`,
`not_required`). No production path moves these three domains to Cordis yet;
that cutover is its own ADR-036 §5 slice.

**In-process maintenance handoff.** `POST /api/runtime/maintenance/backup`
(authenticated operator with stable ownership continuity, body
`{"confirm": "backup"}`) starts a workspace backup from the running backend
through the state provider and answers `202` once the gate has closed. The
step runs as a worker-owned task, so a server shutdown never waits on this
request. It refuses with 409 before closing anything unless every mandatory
provider is active, no other maintenance runs, the worker is not shutting down
and, in production, it holds the owner lease (`state_maintenance_unavailable`,
`state_maintenance_in_progress`, `state_maintenance_lease_missing`).

Then the `get_session` gate closes (`maintenance`): new sessions fail
`state_provider_maintenance`, HTTP routes and authentication answer one typed
503 (`recovery_action: retry_after_maintenance`), and dependent Cordis
callbacks block `native_provider_state_unavailable` instead of fencing the
child. The open sessions drain; the last one to close wakes the step. There is
no time bound. Instead `GET /api/runtime/maintenance` reports the phase
(`draining`, `copying`, `resuming`) and the number of sessions still open, and
`POST /api/runtime/maintenance/abort` ends a step that is still draining
(`state_maintenance_aborted`; 409 `state_maintenance_not_abortable` once it is
copying). Only those two routes may authenticate through the closed gate, and
only until the copy starts. Shutdown aborts a draining step as its first
teardown step, before any service stops (`state_maintenance_shutdown`). An
aborted step copied nothing, so the gate reopens at once and the outcome is
audited.

After the drain the engine is disposed and the WAL is checkpointed into
`seraph.db` (`state_maintenance_checkpoint_busy` when another connection holds
it; nothing is copied). The existing `backup_workspace` then writes the archive
to the default backup directory under the held lease (the fence marker; no
second lock is opened, and the host CLI's fence stays refused while the
backend runs). A cancelled caller still waits for the archive step. The gate
stays closed while the state provider re-runs every mandatory predicate (with
the audit write probe) and writes one `runtime_state_maintenance` audit event
inside its own resume scope; it reopens only if all of that passes. Otherwise
it is left `failed` until restart (`state_maintenance_resume_failed` for an
untyped failure, raised typed), the outcome and archive receipt are kept in
`last_maintenance` but not audited. Shutdown waits for a step that is already
copying before it closes the gate and releases the lease; that copy's gate
stays closed for the shutdown. Facade receipts are kept across the window.

A Cordis child (re)started during a window
([#1344](https://github.com/seraph-quest/seraph/issues/1344)) never runs its
provider handshake against it. The worker counts windows: the reports step
(`current_reports`, given the starting host) and the facade activation step
both refuse a boot while a window is open, and the activation step also
refuses a boot whose reports were read before a window that has since opened.
That boot is `blocked` with `provider_handshake_deferred_maintenance` (with
its recovery text), admits nothing and its child is stopped; no job, effect
or callback is touched. The worker records the boot's nonce. When the window
ends with the gate reopened (a passing resume, or an abort while draining),
each recorded boot is restarted once through the host's normal start path
(`CordisHost.restart_deferred`), so it sends fresh reports and gets facade
receipts for its new boot nonce. If the window had already ended, the restart
is scheduled at once, but only when that window left the gate open. The
restart runs only if the host is still that blocked boot (same nonce and
reason, clean cleanup) and, checked under the host's lifecycle lock, still has
the provider sources that boot had and a worker that is not shutting down; a
host stopped, restarted, fenced or torn down since is left alone, so a restart
never admits without its reports and facade answers. There is no retry loop and no timer. A
failed resume leaves the boot blocked and typed, and a shutting-down worker
refuses the handshake outright. A child that keeps running through the window
keeps its facade receipts. In-process child restarts are not reachable on
`develop` today (only backend startup starts the child). Restore and rollback replace
the live workspace root and stay with the host CLI against a stopped backend.
Residual risk: a sync writer that bypasses `get_session` during the copy is
caught only by the backup's own checks, which compare the database's size,
schema and row counts, not its content.

### Pinned trust domains and composition dump (#1198)

ADR-036 §3 pins the `seraph-trust` services. `runtime_plugins/trust.py` is the
one code copy of that table (`TRUST_SERVICES`) and of the §5 domain-to-bundle
map (`DOMAIN_BUNDLES`). Five domains have frozen owner rows today
(`PINNED_DOMAINS`): `seraph.state.v1`, `seraph.authority.v1`, `seraph.audit.v1`
(#1024), `seraph.tasks.v1` (#1198) and `seraph.vault.v1` (#1199).
`seraph.inference.v1`, the execution guard and operator authentication are
listed with `owner_row_frozen: false`: named as pinned targets, not yet
enforced.
`ownership.PYTHON_HOSTED_DOMAINS` is the same set.

`is_pinned_domain` is the one predicate. A pinned row is always the legacy
owner with the fixed legacy digest: `register_cutover_domain` refuses a pinned
domain, `transition_domain` and `POST
/api/runtime/composition/domains/{domain}/owner` refuse it with
`composition_owner_not_transferable` (HTTP 409) and first write a
`runtime_composition_pin_refused` audit event (domain, target, path, reason)
in its own transaction, and `transition_owner` refuses any owner or digest
change before writing. A legacy-to-legacy epoch fence (draining, blocked at a
higher epoch, ready) is not a transfer and still works, so an epoch change
still blocks unstarted jobs bound to the old tasks epoch. An inventory whose
tasks row names any other owner fails closed (`composition_inventory_invalid`).

The composition dump (`runtime_plugins/composition_dump.py`, schema
`seraph-composition-dump.v1`) is read-only. It lists each declared bundle with
its domains; per domain the owner kind, epoch, state, owner digest, the
reviewed Cordis provider digest and, live, the plugin state the child reports;
the Cordis kernel facts (version, profile id, package and composition digests);
the pinned domains and trust services; and, since #1204, the validated
`profile` and the `effective_patch` rows (see below; the live dump reports
`profile: null` only in a process that never booted through the lifespan). Only reason codes, digests,
epochs and fixed names pass through; it reads no settings, environment values
or vault content. The live dump is `composition` in `/api/runtime/status` and
`GET /api/runtime/composition/dump` (authenticated). `./manage.sh -e dev
composition dump [--node /absolute/node]` prints the offline dump: it runs
keyless (`env -i`), opens the managed local workspace's `seraph.db` read-only,
checks the reviewed Cordis package without starting the child, and exits
non-zero unless the inventory decodes, every declared domain has an owner row
(a partially seeded inventory shows those domains as `state: "missing"` and
fails; the next Seraph start seeds them) and the profile validates. It is
dev-only and refused for `-e prod` before any env file is read; production
reads the status route. A Cordis host snapshot that fails is reported as
kernel `state: "unavailable"` in the live dump instead of failing the route.

### Optional Coach bundle (#1471)

The reviewed `seraph-coach` bundle is off by default in every profile. To select
it, add the following row to the existing `rows` list in the workspace's
`composition.patch.json`, then restart through the normal managed lifecycle.

```json
{"id": "seraph.coach.v1#enabled", "value": true}
```

A missing row or `false` leaves Coach off on the next start. Keep the patch's
existing schema and other rows. No environment flag or profile patch can select
Coach. Selection starts its reviewed service and grants no data access,
consent or inference. Journal and conversation features are tracked under
[the Coach epic](https://github.com/seraph-quest/seraph/issues/1470).

The authenticated composition dump shows the selected state, its source and the
reviewed plugin identity. `/api/runtime/status` checks the running plugin and
reports the Coach readiness seam. The dev offline dump shows what
the next start will select. The first enabled start moves only the Coach owner
after the Cordis tree proves it. Turning Coach off leaves its stored state and
owner epoch in place. The readiness seam refuses access while off, during
management-only startup, or if the reviewed plugin or canonical state provider
is unavailable. See [ADR-041](./decisions/041-opt-in-bundles-and-coach-service.md).

### Coach journal (#1473, #1598) {#coach-journal-1473}

The selected Cordis Coach service attaches a retained Python journal provider.
The HTTP routes project that service. The provider rechecks the exact owner
epoch and current operator credential inside the canonical transaction at every
read or effect. When Coach is off, the journal has no serving path. The
canonical database and its ordinary backup and restore retain the journal.
The standalone Keel SQLite import route (`POST /api/coach/journal/import-keel`)
was removed (#1598); Coach stores and serves its journal natively in Seraph.

A private full-text search takes its query in a POST body and returns only
active records owned by the current operator. The journal keeps manual records,
practice and principle outcomes with the same owner scope. Its activity shows
completed exercises and its rhythm settings hold the operator's daily, weekly
and rest-day choices. Drafts remain drafts until
kept. Calibration counts kept and reviewed decisions with a recorded
confidence and outcome, and shows the score after ten such reviews.

Trashing or discarding a record keeps it available for undo. Restore and
permanent deletion apply only to the exact Trash revision. Restoring a linked
Goal uses the Goals service and refuses an independently changed Goal.
For an earlier login root, explicitly select the historical Goal in the
ownership recovery flow and create fresh work. Supply that recovery receipt
when restoring the journal link. The new current Goal receives the link, and
the historical Goal and authority remain unchanged. Purging the private link
leaves the ordinary Goal in place. Permanent delete and Empty Trash require
explicit confirmation. Empty Trash also requires the exact set shown to the
operator. With the managed scheduler
enabled, the selected Coach provider checks Trash hourly. The default retention
is 30 days, and the operator can change it or select never. Turning Coach off
stops access and its retention job.

### Coach in the cockpit (#1475)

After the optional bundle is selected and its current Cordis owner is active,
**Coach** appears in the workspace navigation. It has its own Home, Journal,
Conversations and **Where you are** pages. The default-off cockpit has no Coach
navigation or Coach requests. A previously saved runtime status does not
activate the pane.

Home lists cooled pains, decisions ready for review, the weekly review and
unkept drafts using journal records and activity. **Hide until tomorrow** keeps
the chosen item off this browser's list until the next calendar day. The browser
stores the dismissal day and item reference, without the journal text. The
**Pain** button adds a 1–10 intensity choice to the message box and saves a pain
directly to the journal. Ordinary messages require the available Coach
conversation route. The privacy line displays the status reported by that route.
When the text route allows only NEAR and the sealed machine is not verified, the
route reports `coach_near_attestation_required`, nothing is sent, and the message
box says the sealed model needs verification before Coach can send messages. A
turn refused with that code says the same.

The Journal shows kept records by kind and a separate Drafts filter. Search
submits privately to the selected Coach provider. Cockpit search also includes
matching Coach records while the bundle is active. Open a record to edit its
current revision or record whether a kept principle helped. Record and
conversation removal moves the entry to Trash and offers **Undo**. **Delete
forever** and **Empty Trash** ask for confirmation. Restoring a linked Goal
to a later login root uses the existing confirmed fresh-work journal ID.

The conversation view reads the saved Coach transcript and uses its current
revision to continue. Only an adopted reply appears in the transcript.
Suggested records require their displayed confirmation before saving. A saved
draft can then be kept, edited or discarded. **Where you are** shows seven
calendar days of journal activity against the recorded rhythm. **I did it**
logs supported exercises completed away from the cockpit.

Use Enter to send, Shift+Enter for a line break, ⌘Enter to keep a draft,
⌘Z to undo a removal, / to focus journal search, and Esc to step back one
level: it leaves the pain scale, then closes a confirmation, an open record, an
open conversation, or clears the journal search. ⌘K stays the cockpit's own
search, lists matching Coach records while the bundle is active, and closes with
Esc.

The cockpit's Coach request and response types come from one generated client
([#1519](https://github.com/seraph-quest/seraph/issues/1519)). Every
`/api/coach/*` route declares its response model, any request body and the
thread revision header in the backend OpenAPI export. A body route still reads
and checks its own JSON body, with the same limits and error codes.
`npm run generate:coach-contracts` in `frontend/` rewrites
`coach.schema.json` and `coachApi.generated.ts`, so a contract change shows as
a committed diff.

### Coach conversation tools (#1543)

A Coach conversation turn offers the model the six reviewed record tools
(`save_pain`, `save_issue`, `save_principle`, `save_decision`,
`save_self_image` and `save_win`), each a guarded proposal that the operator
confirms before it is saved. The preset's remaining eight Keel tools are
deliberately not offered in a conversation. Each is recorded with its reason in
`backend/src/coach/record_tools.py` (`NOT_OFFERED_TOOLS`), and a test pins the
decision:

- `record_principle_outcome`, `review_decision` and `log_practice` act on one
  existing record and need its id, which a conversation turn never carries. The
  journal already accepts each on an open record, and the cockpit uses those
  routes.
- `save_goal` writes ordinary Seraph Goals through the Goals service (#1473).
  Goal creation already exists in the cockpit's Goals surface; conversation
  proposals confirm into the journal only.
- `log_exercise` and `set_rhythm` are not journal records. The cockpit already
  logs a completed exercise with the operator's explicit **I did it** action,
  and the journal already accepts rhythm through `PUT /api/coach/journal/rhythm`.
- `search_records` is a read tool: one coach turn makes exactly one governed
  model call, with no tool-result loop. Journal search is already offered to
  the operator through the cockpit's journal search and ⌘K palette.
- `complete_weekly_review` has no Seraph surface to wire to. Offering it would
  invent a new weekly-completion surface instead of wiring an existing one.

The reply is trimmed after arrival, not while streaming. A coach turn is one
bounded, non-streaming model call: the whole reply arrives first, the reply
limiter validates it and keeps at most the first unquoted question with its two
preceding sentences, and an oversized or invalid reply becomes the fixed
question. Only that trimmed reply is stored in the transcript and displayed.

A saved Coach section deliberately does not persist across a reload: the
cockpit layout store normalizes the Coach section to Home when it persists and
when it migrates, so a reload always starts from Home. Within a session, a
saved Coach section is kept while the runtime status is still pending or
degrades to a retained receipt, instead of being evicted to Home, and it falls
back to Home only once the live runtime status has arrived and confirmed Coach
is off. A previously saved runtime status still does not activate the pane.

### Coach check-ins (#1476)

With the Coach bundle enabled, the authenticated journal accepts morning and
evening preferences at `/api/coach/journal/checkins/preferences`. Each
preference is a local hour and minute in `USER_TIMEZONE`. A null preference
disables that reminder. Both start off. The managed scheduler stages a due
reminder in the held insight store, where it stays until a local surface can
receive it, the day is answered, or the next due day replaces it.

Turning the bundle off removes every Coach route, job and timer, but keeps the
held reminder rows in the canonical store like all Coach data
([ADR-041](./decisions/041-opt-in-bundles-and-coach-service.md) §3).
Re-enabling is a restart. After the bundle is proven, the staging tick
re-derives each owner's pending day from the canonical preferences and the
current local time, rechecking the current Coach owner epoch inside the same
transaction. Staged rows carry no readiness, ownership or consent across the
toggle: a stale held day is resolved on the first tick after re-enable —
replaced by the next due day of the same kind, or dropped when that day was
already answered or delivered.

The cockpit uses its authenticated WebSocket connection. A paired desktop
daemon using the local operator root can receive the same reminder through
its existing native notification outbox. Both wait for the shared held-presence gate. Away, meeting, deep work,
winding down, focus mode and unknown activity keep the reminder held. The
handoff is reserved once per kind and day in the canonical database. If the
process stops after the handoff is reserved, Seraph treats delivery as uncertain
and avoids a second interruption. A cockpit socket that closes before sending
restores the held day. An expired native claim that never reached the OS may
be retried while the same held day is current. The notification contains only the kind of
check-in. Journal content stays in private Coach.

Read a private morning rehearsal focus at
`GET /api/coach/journal/checkins/morning/focus`. It chooses an active,
confirmed principle that was rehearsed least recently, favoring principles
used more often when equally recent. If none is eligible, it offers the
latest kept self-image. To mark a check-in answered, send an authenticated
`POST /api/coach/journal/checkins/{kind}/answer`. An evening answer before
04:00 belongs to the previous day.
The same day can be marked answered more than once without duplicating
activity. Coach reminders use their own preferences and stay separate from
the existing daily briefing, evening review and weekly review.

### Coach work evidence controls (#1477)

When the Coach service is active, **Settings → General → Coach work
evidence** shows separate switches for Goals and programme follow-through,
Work board, daily briefing, end-of-day report, and calendar busy time.
Each switch starts off and is stored in the operator's private Coach settings
row with an audit event. Changing a switch takes effect at the next read,
without restarting Seraph; evidence already shown stays in its conversation.
Turning the Coach bundle off retains the switches and prevents every read
([ADR-041](./decisions/041-opt-in-bundles-and-coach-service.md) §5).

The authenticated Coach evidence endpoints (`GET /api/coach/evidence`,
`GET /api/coach/evidence/settings` and `PUT /api/coach/evidence/settings/{source}`)
return only typed summaries: closed fact labels and counts, never source
text. Goals and Work board use the current operator and session; programme
follow-through uses the current operator identity. The existing briefing and
end-of-day report receipts and the observer calendar feed have no operator
attribution, so those summaries are available only in a workspace with one
operator identity. Calendar reads only recorded busy intervals from that
operator's observer snapshot; no screen content, message body, report
narrative or event name is read, and screen-derived data stays off under its
existing consent and profile-proof rules. Each read rechecks the Coach
activation, the owner identity, the settings revision and the owning domain's
readiness inside the canonical writer transaction, and every read is a typed,
read-only grant on its owning service.

A settling private turn whose approach has an evidence purpose — principle or
rehearsal, decision review, or reflection — attaches the selected source
summaries to its private turn receipt, and the authenticated thread read
returns them with the settled reply. The facts are absent from later model
and journal proposal inputs, and no record or outcome is ever saved from
evidence alone: the operator chooses whether to record an outcome or a
reflection.

### Seraph on iPhone (#1478, #1627)

The iPhone app is consolidated into Tauri 2 (`seraph-rs/apps/seraph-app` sharing
`@seraph/pixel-ui` and `seraph-rs/crates/seraph-core`, replacing the retired
Expo `mobile/` tree). It connects only to Seraph's Tailscale HTTPS address or
paired `.ts.net` credential, and surfaces a visible Tailscale/SideStore VPN banner
whenever another tunnel (such as SideStore's 7-day refresh VPN) displaces
Tailscale. When the Coach bundle is active and the cockpit is
open at its `ts.net` address, **Settings → Accounts → Coach on iPhone** creates
a pairing through the node pairing store (`/api/nodes/pairings/coach-phone`,
scope `coach.use`) and shows its one-time code. **Revoke** ends it. Pairing and
revocation each write an audit event that names only the pairing.

A phone request carries `X-Seraph-Coach-Pairing` and its bearer credential.
It is accepted only for the closed list of phone routes the app uses
(`PHONE_ALLOWED_ROUTES = COACH_PHONE_ROUTES + MOBILE_SERAPH_ROUTES` in
`backend/src/auth/coach_phone.py`): journal records and drafts, keep and
discard, search, threads, activity, rhythm, morning focus, check-in answers,
conversation status, turns, proposal confirmation, `/api/voice/{status,stt,tts}`,
and session listing/search/messages. Every other route refuses it with
`403 coach_phone_scope_forbidden` before authentication. A request with a cookie or an `Origin`, from a non-Tailscale
peer, or over plain HTTP is refused with `403 coach_phone_transport_denied`.
The credential is not a session: without its pairing header it is an unknown
token, and a desktop daemon's credential cannot pass as a phone. With Coach off
or not ready, every phone request answers the typed `503` before the pairing is
read; listing and revoking pairings still work, so a lost phone can always be
cut off.

A phone pairing is independent of any browser login. Signing out of the
cockpit, or a cockpit login idling out or reaching its absolute age, never ends
it, and a later login of the same operator still lists and revokes it. It ends
only when:

1. the operator revokes it in **Settings → Accounts → Coach on iPhone**
   (`401 coach_phone_pairing_revoked`);
2. the operator identity is revoked or gone (`401 coach_phone_owner_revoked`);
3. the configured sign-in secret changes (`401 coach_phone_sign_in_changed`).
   The pairing stores a keyed digest of the secret, never the secret itself;
4. a workspace restore invalidates its vault credential
   (`401 coach_phone_pairing_invalid` or `coach_phone_pairing_revoked`).

A request admitted just before any of these is refused again inside the Coach
journal writer. A Coach turn started from the phone carries the pairing's proof
in its declared authority, and its admission and every native step recheck
that proof in place of the login's state, so a phone turn keeps running after
the cockpit login has ended while a browser turn on that ended login is refused.

Reminders are local notifications on the phone (`UNUserNotificationCenter`);
there is no push server and `aps-environment` is stripped for free-Apple-ID
SideStore signing. The `AppIntents` Action Button shortcut (`"Talk to Seraph"`)
launches voice capture directly. Packaging scripts live under
`seraph-rs/apps/seraph-app/scripts/`. The physical iPhone check is still open.

### Bundles, named profiles and the patch layer (#1204)

This is A3.3 slice 1 (#1026) of ADR-036 §4/§6. It is part of the composition
bootstrap, not a plugin. `runtime_plugins/profiles.py` holds three reviewed
catalogues:
- **Bundles** (`BUNDLES`): `seraph-trust` (pinned), then the core bundles
  `seraph-agent`, `seraph-models`, `seraph-capabilities`, `seraph-domains` and
  `seraph-lifecycle`, which carry today's domain rows (`trust.DOMAIN_BUNDLES`).
  Then come the app bundles `seraph-cockpit`, `seraph-channels`, `seraph-edge` and
  `seraph-headless`, and the opt-in bundle `seraph-coach`.
- **Profiles** (`PROFILES`):

  | Profile | Bundles | `DEPLOYMENT_ENVIRONMENT` | Env file |
  | --- | --- | --- | --- |
  | `local` | trust, core, cockpit, channels and edge | any non-production value (as auth and the worker accept) | `.env.dev` |
  | `prod` | trust, core, cockpit, channels and edge | `production` | `.env.prod` |
  | `headless` | trust, core, `seraph-channels`, `seraph-headless` | either | either |

  `COMPOSITION_PROFILE` selects one. Empty derives it: `production` gives
  `prod`, and anything else gives `local`. So an install that never sets it boots
  exactly as before. `test` is not a profile.
- **Patch rows** (`PATCH_ROWS`): one boolean row per composition flag (#1206).
  Each names its environment base layer, a typed schema (the values a patch may
  set), its default, the stage of its env base layer and its removal issue:

  | Row | Env base layer | Values | Default | Env stage | Removal |
  | --- | --- | --- | --- | --- | --- |
  | `seraph.scheduler.v1#enabled` | none (retired, #1337) | `false`, `true` | `true` | retired | #1337 |
  | `seraph.delegation.v1#enabled` | none (`USE_DELEGATION` retired, #1338) | `false`, `true` | `false` | retired | #1338 |
  | `seraph.scheduler.v1#screenshot_folder_ingest` | none (`SCREENSHOT_FOLDER_INGEST_ENABLED` retired, #1339) | `false` only | `true` | retired | #1339 |
  | `seraph.scheduler.v1#screenshot_observation_digest` | none (`SCREENSHOT_OBSERVATION_DIGEST_ENABLED` retired, #1340) | `false` only | `true` | retired | #1340 |
  | `seraph.scheduler.v1#end_of_day_report` | none (`END_OF_DAY_REPORT_ENABLED` retired, #1341) | `false` only | `true` | retired | #1341 |

  The two screenshot rows and the end-of-day report row are disable-only: they
  start observation, a screen-derived prompt or a screen-derived report, so a
  patch may turn them off but never on (ADR-036 §6). The screenshot-folder row gates both the ingest and the
  analysis job.

**Boot order.** The lifespan calls `boot_profile()` before the provider worker
takes the workspace lock. That function applies the layers in a fixed order:
profile bundles, then the profile's own patch, then the optional operator
patch `<workspace>/composition.patch.json`, which looks like this:

```json
{"schema": "seraph-composition-patch.v1",
 "rows": [{"id": "seraph.scheduler.v1#enabled", "value": false}]}
```

The file must be a regular file (never a symlink, FIFO or device) owned by the
service user, root or the workspace directory's owner (a host-written file in
a container bind mount), and must not be group- or world-writable. Agent file
tools and process-tool path arguments are denied it
(`_AGENT_DENIED_RUNTIME_PATHS`). A script the agent writes and runs through the
process runtime (`python`/`node` with a workspace script) can still write it,
as it can `mcp-servers.json`; the worst result is a refused boot or a flipped
scheduler row, tracked in #1216. It is a declared canonical workspace state
path, so backup and restore carry it. It must be 16 KiB or smaller, and it is
parsed as closed JSON that refuses duplicate keys.

**Refusal.** Any refusal raises `CompositionProfileInvalid`, so nothing boots: no
lock, no database, no provider. The fix is logged (`Composition refused:
<reason> …`). Profile reasons:
- `profile_unknown`;
- `profile_environment_mismatch`: for example `prod` in development, or `local`
  in production;
- `profile_env_file_mismatch`: the managed launcher read a different env file
  than the profile names (`local`: `.env.dev`, `prod`: `.env.prod`; `headless`
  names none). `manage.sh` and both Compose files pass the file they read as
  `SERAPH_LAUNCHER_ENV_FILE`; a process no managed launcher started has
  nothing to compare (#1417);
- `profile_no_login_forbidden`;
- `profile_trust_bundle_missing`: `seraph-trust` is absent or not first;
- `profile_core_bundle_missing`, `profile_bundle_unknown`,
  `profile_bundle_duplicate`.

Patch reasons:
- `patch_row_pinned`: any row on a `seraph-trust` domain, including inference
  and the vault;
- `patch_row_security_setting`: `operator_auth_*`, deployment environment, bind
  host, journal secrets, vault key, and every security switch #1206 classified
  (see below);
- `patch_provider_unreviewed`: no alternative provider is catalogued;
- `patch_value_consent_gated`: `true` on a disable-only row;
- `patch_row_unknown`, `patch_value_invalid` (non-boolean, so no string can carry
  a credential), `patch_row_duplicate`, `patch_row_invalid`, `patch_invalid`,
  `patch_too_large`;
- `operator_patch_unsafe`, `operator_patch_invalid`, `operator_patch_too_large`.

Recovery: fix or remove the patch file, or correct `COMPOSITION_PROFILE`, then
restart. The logged fix names a row only when it is catalogued; any other row
id from the file is `redacted`.

**Effective values.** Each row's reader (`scheduler_enabled()`,
`delegation_enabled()`, `screenshot_folder_ingest_enabled()`,
`screenshot_observation_digest_enabled()`, `end_of_day_report_enabled()`)
returns the last patch layer's value, or the row's catalogue default when no
layer set it. Every row is retired (#1337, #1338 to #1341), so no reader reads
an environment value; boot refuses a retired flag whose value would change. The
readers are:
- scheduler: the engine (`init_scheduler`), the runtime lifecycle's scheduler
  domain, the background-inference status and the programme digest gate;
- delegation: the agent factory, the `delegate_task` tool, the native tool
  registry, `/api/tools`, the operator governance/status payloads and the
  Cordis agent-turn preset and owner checks;
- screenshot folder: the ingest and analysis jobs, their start times and
  `/api/settings/screen-analysis` `auto_ingest_enabled`;
- digest: the digest job, its start time and the screen-derived prompt policy;
- end-of-day report: the report job and `/api/settings/screen-analysis`
  `reports.enabled`.

The settings payload names each row in `control_row`; `control_env` no longer
names the retired `SCREENSHOT_FOLDER_INGEST_ENABLED` or
`END_OF_DAY_REPORT_ENABLED`, only the settings that are still env settings.

**Removal path for the env base layer (#1206).** Each row's `env_stage` is
one of:
- `supported`: the env flag is the base layer;
- `deprecated`: still the base layer, so nothing changes, but each boot that
  sets the flag logs a warning naming the row and writes one
  `composition_env_flag_deprecated` audit event (also when a patch row overrides
  it: "deprecated; overridden by patch row …"). The row's stage, not where its
  value came from, chooses the event. A flag can be retired no earlier than
  the release after the first release that ships it deprecated. No row is
  deprecated now; `USE_DELEGATION`, `SCREENSHOT_FOLDER_INGEST_ENABLED`,
  `SCREENSHOT_OBSERVATION_DIGEST_ENABLED` and `END_OF_DAY_REPORT_ENABLED` were
  deprecated in v2026.12.2 (#1434) and are retired now;
- `retired`: the flag is no longer read. A value still set to the default is
  ignored, as is any value a patch row covers (audited
  `composition_env_flag_ignored`). A non-default value with no patch row refuses
  boot with `env_flag_retired`. The logged fix gives the exact row to add (the
  row's non-default value), the whole patch-file document for a new file, and
  what deleting the flag alone would turn back on or off. Every row is retired:
  the scheduler (#1337), delegation (#1338), screenshot-folder ingest (#1339),
  the screenshot digest (#1340) and the end-of-day report (#1341). Only a row in
  `<workspace>/composition.patch.json` changes them: for example
  `{"id": "seraph.delegation.v1#enabled", "value": true}` turns delegation on and
  `{"id": "seraph.scheduler.v1#end_of_day_report", "value": false}` turns the
  report off. The inventory lists each old flag as `removed` so a stale value is
  still handled.

"Set" means the environment or the env file supplies the flag (pydantic's
`model_fields_set`); a default never counts. The audit step runs in the
lifespan once the provider worker has opened the state gate, and an unwritable
audit never blocks boot. Each flag's removal is its own issue (#1337 to #1341).

**Classified flags.** `inventory.ENV_FLAGS` classifies every name found by
three scans:
- every boolean settings field in `config/settings.py`, including
  `StrictBool`, `Optional`/`Union`/`bool | None` and `Annotated` forms and
  nested models;
- every `$NAME_ENABLED` or `${NAME_ENABLED...}` reference in `manage.sh`;
- every variable `backend/src` reads directly from the environment, with module
  string constants and their imports resolved.

Non-flag environment reads (credentials, paths, platform and server-process
variables, a test canary) are listed in `inventory.ENV_READS`. Reads whose name
is computed at runtime are listed in `DYNAMIC_ENV_READS`. The string selectors
(`SCREEN_ANALYSIS_PROVIDER`, `SERAPH_HOST_MODE`, `SERAPH_MANAGEMENT_ONLY`) are
hand-kept and review-only; the retired `SERAPH_VLM_MODE` is no longer one (ADR-040).
Each flag is a `row`, a `security_switch`, `removed` or `not_composition`, and
`tests/test_composition_env_flags_1206.py` fails on an unclassified or stale
name. The security switches stay startup-validated environment settings:
- authentication: `OPERATOR_AUTH_LOCAL_NO_LOGIN`,
  `OPERATOR_AUTH_ALLOW_UNAUTHENTICATED_TESTS`, `OPERATOR_AUTH_COOKIE_SECURE`;
- pinned inference (ADR-036 §3): the `OPENROUTER_*` routing booleans,
  `NEAR_TEE_CATALOG_REFRESH_ENABLED`, `LLM_LOG_ENABLED`,
  `SCREEN_ANALYSIS_PROVIDER`;
- consent and privacy: `SCREEN_DERIVED_LLM_ALLOW_REMOTE`,
  `SCREEN_DERIVED_LLM_REQUIRE_PROFILE_PROOF`, `END_OF_DAY_REPORT_LLM_ENABLED`,
  `LLM_LOG_CONTENT`, the observer's direct reads `SERAPH_SCREEN_ANALYSIS_PROVIDER`
  (an alias of `SCREEN_ANALYSIS_PROVIDER`), `SERAPH_SCREEN_ANALYSIS_ENABLED` and
  `SERAPH_PRESERVE_SCREEN_CAPTURES`, and the launcher's `DAEMON_ENABLED` (native
  screen capture);
- egress and transport: `EMAIL_REPORTS_ENABLED`,
  `EMAIL_REPORTS_PREVIEW_REQUIRED`, `SMTP_USE_TLS`;
- execution: `REPO_SANDBOX__ENABLED`, `REPO_SANDBOX__REQUIRE_ISOLATION`, and the
  launcher's `PROXY_ENABLED` (stdio MCP proxy).

`DEBUG`, `DATABASE_ECHO` and manage.sh's own `TRACE_WAS_ENABLED` are not
composition. The composition dump shows two fields:
- `profile`: `state`, `profile_id`, `source` (`explicit` or
  `deployment_environment`), `env_file`, `bundles`, `operator_patch`
  (`present` or `absent`) and `digest`. When the profile is invalid it shows
  `state: invalid`, `reason`, and `row_id` only when the row is catalogued
  (otherwise `redacted`).
- `effective_patch`: the rows that patch layers set, with their layer.
- `patch_rows` (#1206): the row catalogue with values, default, env stage and
  removal issue.
- `env_base_layer` (#1206): for the booted profile, each row's `env_set` and
  `source` (`patch`, `env`, `default` or `ignored`). The offline dump never reads
  the environment, so it shows `read: false`.

Each bundle also carries `kind` and a `status` of `selected` or `not_selected`.
The status is `declared` when no profile booted. `./manage.sh -e dev
composition dump` passes only `COMPOSITION_PROFILE` and `DEPLOYMENT_ENVIRONMENT`
into its keyless run.

**Not yet built:**
- Bundles select code only through the profile's bundle list and the opt-in row:
  `headless` leaves the `seraph-cockpit` and `seraph-edge` plugins out
  (#1210/#1211) and the operator patch row selects `seraph-coach.v1` (#1471);
  trust and core bundles are always the one reviewed `runtime/cordis/profile.json`.
- Only the scheduler row's env base layer is retired (#1337); the other four
  flags' removal is #1338 to #1341.
- The offline dump cannot show a retired-flag refusal, because it never reads
  the environment.

### Source inventory (#1205)

This is A3.3 slice 2 (#1026, design §5). `runtime_plugins/inventory.py` is
data plus a pure AST scan: it imports no runtime service, starts nothing and
changes no composition. Its coverage is the lifecycle shapes the scan
recognises, not every line of runtime code.

**What the scan finds.** Each finding is a `module:symbol` key and a shape:
- `lifecycle_method`: a `def start`/`def stop`, keyed by its class;
- `scheduler_job`: an `add_job` call, and each system-job literal, keyed
  `init_scheduler[job=<id>]`;
- `router`: an `APIRouter`, an `add_api_route` call, or a route declared on the
  FastAPI `app`;
- `websocket`: a `@router.websocket` endpoint;
- `app_factory`: a `FastAPI(...)` construction;
- `background_task`: `asyncio.create_task`/`ensure_future`, the loop and
  `asyncio.TaskGroup` forms, and `track_task` (a repository's `create_task`
  method is not one);
- `thread`: `threading.Thread`/`Timer`, `concurrent.futures.ThreadPoolExecutor`,
  `asyncio.to_thread`, the tracked `run_in_tracked_thread`/`start_tracked_thread`
  and any `.run_in_executor(...)`;
- `subprocess`: exactly `subprocess.Popen`/`run`/`call`/`check_call`/
  `check_output`/`getoutput`/`getstatusoutput`,
  `asyncio.create_subprocess_exec`/`create_subprocess_shell`, `os.system`/
  `os.popen`, `pty.spawn`/`pty.fork`, `multiprocessing.Process`/`Pool` (also
  through `get_context()`), `concurrent.futures.ProcessPoolExecutor`, the
  `os.fork`/`forkpty`/`spawn*`/`exec*`/`posix_spawn*` prefixes, and a loop's
  `subprocess_exec`/`subprocess_shell`;
- `process_hook`: `atexit.register`, `signal.signal` and any
  `.add_signal_handler(...)`;
- `lifespan_step`: a step call in the `src.app` lifespan functions, keyed
  `<function>[step=<callee>]`, plus `@app.on_event` handlers and
  `add_event_handler` calls;
- `composition` (#1026): a `compose_application(...)` or `TestClient(...)` call,
  or an assignment to `.lifespan_context`. Only the two serving entries and the
  eval harness's test helper have one.

**One composition per process (#1026).** `compose_application` refuses with
`composition_already_running` while a provider worker is attached, before it
touches anything. The eval harness's entry points (`run_benchmark_suites`,
`run_runtime_evals`) refuse with `benchmark_proof_offline_only` while a
composition is live, so no operator benchmark route runs harness scenarios in
the serving backend: `/api/operator/benchmark-proof` returns the cockpit's shape
from the static suite catalogue with that posture and the offline command, and
the other benchmark routes answer a typed 409. The scan also refuses an import
of a `test_helper` row's symbol from other `backend/src` code, and an import of
the harness except through `run_benchmark_suites`, whose first statement must
be the refusal.

Names resolve through each module's imports, so `import subprocess as sp`,
`from subprocess import run` and `from concurrent import futures` reach the same
form. **Known limitation:** a call reached only dynamically is invisible to the
scan. That covers `getattr`, `importlib`, `__import__`, `exec`/`eval`, and a
callable first stored in a variable or attribute. Review has to catch those.

**Where each finding goes.** Every finding is in exactly one table:

| Table | Holds | Each row states |
| --- | --- | --- |
| `OWNERS` | a responsibility whose domain row exists in `ownership.DOMAINS` | domain, bundle, provider (`python` or `node`), required |
| `GAPS` | a responsibility with no plugin owner yet | planned seam, bundle, provider, required, owning work, reason |
| `EXCLUSIONS` | not a plugin by decision | kind (`bootstrap`, `utility`, `contract`, `test_helper`) and a one-line reason |

Each row states its bundle and required flag explicitly. `row_problems` checks
them against the catalogues:
- an owner's bundle must be the one `trust.DOMAIN_BUNDLES` gives its domain;
- `required` is true exactly for `seraph-trust`;
- a gap's bundle must match its planned seam;
- a gap's seam must not already be a domain;
- a gap's owner must be a tracked issue listed in `GAP_OWNERS`.

There are no gaps left (`GAPS` is empty since #1211): every finding is an owner
or an exclusion. How the former gaps were closed:
- since #1208 every router and WebSocket endpoint, the request-scoped threads
  and tasks of the API handlers, the REST and WebSocket chat turn workers, the
  composition owner-transition API, the native folder dialog and the
  operator-report routes that spawn the strategy-claim scan are `OWNERS` rows
  of `seraph.settings.v1`, `seraph.http.v1` and `seraph.websocket.v1`;
  since #1211 `create_app` (a pure factory) and the home projection are rows
  of `seraph.http.v1`, and the composition's loading of the saved observer,
  tool and approval modes, which happens in every profile, is a row of
  `seraph.state.v1`;
- since #1209 the observer, capture-upload, screenshot and selected-context
  adapters, the screen retention job, the lifespan's observer mode loading and
  the daemon-pairing consent read are `OWNERS` rows of `seraph.observer.v1`
  (`seraph-edge`), and Telegram of `seraph.channels.v1` (`seraph-channels`),
  both `required: false`;
- since #1211 the managed supervisor starts the Cordis plugin tree; `CordisHost`
  starts no tree and only opens sessions on the supervisor's channel, so it and
  its composition steps are `bootstrap` exclusions. `tree_channel.SpawnedTree`, which
  runs `bootstrap.js` as its own program for `cordis probe` and the tests, is a
  `test_helper` exclusion;
- no `seraph-capabilities` seam remains a gap. Since
  #1327 the browser rows are `OWNERS` of the `seraph.browser.v1` capability
  seam, since #1330 the documents rows of `seraph.documents.v1` (below), since
  #1329 the sandbox, process and tool-package rows of `seraph.sandbox.v1`,
  since #1328 the repository rows of `seraph.repository.v1`, since #1331 the
  MCP rows of `seraph.external-adapters.v1`, since #1333 the mail rows of
  `seraph.mail.v1`, since #1334 the calendar rows of `seraph.calendar.v1`, and
  since #1335 the GitHub CLI reader rows of `seraph.github.v1`.

Every gap cites a tracked issue listed in `GAP_OWNERS`; the guard fails on a gap
whose owner is not one, and on a `GAP_OWNERS` entry no gap uses.

Scheduler-gated system jobs map to the domain `lifecycle.job_domain` gives
them, and the test checks that.

**The guard.** `tests/test_source_inventory_1205.py` fails when:
- a scanned finding is in no table, including a new shape inside an owner that
  is already listed;
- a row is no longer found;
- `row_problems` rejects a row. A planted wrong-bundle row proves this check
  can fail.

A new capability (for example a #1308 child) adds its rows here. Its domain row
must exist before it can be an owner; until then it is a gap.

**Not yet built:** the inventory records ownership only. Since #1211
`create_app()` starts nothing (see
[Pure application factory](#pure-application-factory-1211)), and the Cordis
plugin tree runs in the supervisor ([Managed entry](#managed-entry-1210)). The worker entry
(#1207, below) has its rows under `seraph.state.v1`.

### Passive provider-worker entry (#1207)

This is A3.3 slice 4 (#1026 §7 phase 1, design review items 2, 3, 4 and 7; the
binding resolutions are the v2 addendum on #1026). The managed launchers use it
in serving mode, where it runs the whole application: see
[Managed entry](#managed-entry-1210). The passive mode below hosts only the
providers and is what its own tests spawn.

**Launch.** A parent spawns `worker_launch(...)`, which gives:
- **argv:** `[<pinned venv python>, -I, -B, -c, WORKER_BOOTSTRAP, <backend root>]`.
  `-I` excludes the uninstalled backend from `-m`'s search path, so the fixed
  bootstrap runs `src.runtime_plugins.worker` as `__main__` through `runpy`,
  exactly as `-m` would.
- **env:** exactly `SERAPH_WORKER_PARENT_PID`, `SERAPH_SETTINGS_ENV_FILE` (the env
  file Python reads itself; empty loads none), optional `WORKSPACE_DIR`, a fixed
  `PATH`, and locale/TZ. `SERAPH_WORKER_LAUNCH_FD=3` selects the serving mode.
  The worker refuses any other name, a credential, a
  composition flag or an interpreter flag change with exit 64 before it loads a
  setting.

**Order.**
1. `prctl(PR_SET_DUMPABLE, 0)` (Linux).
2. Invocation check.
3. `PR_SET_PDEATHSIG(SIGHUP)` (Linux), or a kqueue `NOTE_EXIT` watch (macOS),
   then a check that the parent pid still matches.
4. Frame pipes move off fds 0 and 1.
5. Settings load, `boot_profile()`, the workspace owner lock (always held here),
   then `ProviderWorker.activate()`: `state, authority, audit, tasks, vault`, then
   `goals, memory, artifacts`.

**Frames.** Frames are length-prefixed closed JSON with a boot nonce and strict
sequence numbers. The first request is `worker.hello`.
- Control methods are `worker.hello`, `worker.heartbeat`, `worker.status` and
  `worker.shutdown`.
- The ordinary method is `worker.readiness`. Ordinary requests may hold at most
  28 of the 32 in-flight slots, and a queued control response is written before
  queued ordinary responses. The response `seq` is stamped when a frame goes on
  the wire, so it stays strictly +1 in wire order.
- No frame activates or deactivates a provider.
- Payloads carry provider names, states and typed reasons only.

**Stop and exit.** `worker.shutdown` (answered after the lock is released) and
SIGTERM/SIGINT exit 0. Any other SIGHUP exits 75 (`hangup`), and the parent treats
every exit it did not ask for as worker loss. Stdin EOF, a
broken stdout, PDEATHSIG (a SIGHUP while the parent is ending or gone) or kqueue parent exit
give 71. A
busy lock gives 73, a mandatory activation failure 78 and a protocol violation 65.
The full table is `worker_entry.EXIT_CODES`. Every exit writes one
`seraph_worker_exit` JSON line to stderr, with no values.

**macOS** has no `/proc` or `prctl`. The closed env keeps secrets out of
`environ`, and kqueue replaces PDEATHSIG. Receipts are Linux only.

### Pinned credential vault (#1199)

ADR-036 §3 names the credential vault a pinned trust service. The provider
worker hosts it as the mandatory `vault` provider, activated after `tasks`
(dependency: `state`). Its predicate checks that the vault key resolves
(configured, or a regular 0600 `.vault-key`; an absent file is still generated
on first use), that the encrypted `secrets` table is present and readable
(`SELECT id ... LIMIT 1`) and that its `seraph.vault.v1` owner row exists and
is `ready` in a partial inventory. An empty inventory has not been composed
yet (`init_db` seeds it whole, the vault row included) and is accepted. The
key file is opened without following a link, and the opened handle must be a
regular file owned by the backend user with no group or other permission bits.
A root backend (Compose) also accepts a key owned by the workspace directory's
owner, so a workspace created in native host mode keeps starting. Production
preflight applies the same rule when channel signing uses the key file. The predicate
reads no key name or ciphertext and decrypts
nothing. Failures are typed: `vault_key_unavailable`, `vault_key_unsafe`,
`vault_tables_missing`, `vault_storage_unavailable`, `vault_owner_missing`,
`vault_owner_not_ready`, and `composition_inventory_invalid` for a malformed
inventory. A restored `.vault-key` must meet the same ownership rule (for
example `chown` it to the user the backend runs as after copying a backup into
the workspace); otherwise startup refuses it as unsafe.
At startup a failure aborts boot. `authority` runs the same key check first,
because operator local keys derive from the vault key, so a bad key at startup
aborts with `authority_vault_key_unavailable` or `authority_vault_key_unsafe`;
`vault_key_*` appears only on a later status recheck. A recheck failure marks
the provider `failed` and `mandatory_ready: false`.

The vault has its own owner row, `seraph.vault.v1`, in `seraph-trust`. The row
is pinned and frozen at the legacy Python owner like tasks: the same
`is_pinned_domain` predicate, `composition_owner_not_transferable` refusal and
`runtime_composition_pin_refused` audit row apply. A fresh inventory is seeded
with it. On an existing install `init_db` adds it once
(`ownership.introduce_vault_domain_sync`), and only onto the exact post-#1025
inventory with every row decoding. The step inserts one legacy row plus one
`runtime_composition_domain_introduced` audit event (`introduced_by: 1199`). It
touches no other owner row, no `secrets` row and no key file, so stored
secrets stay readable with the same key. Any other inventory is left alone. An
older binary rejects the extra row (`composition_inventory_invalid`), so the
step is forward-only. A restored pre-#1199 backup gains the row on its next
start.

The vault is Python-only (`worker.PYTHON_ONLY`). It has no Cordis plugin or
service method, and its readiness is never sent to the child. In the
composition dump its entry carries only the owner row's codes and the legacy
digest, with `provider_digest: null`. Not yet built: a `seraph.vault.v1`
service seam. Consumers still call `src/vault` (`VaultRepository`, `crypto`)
directly, and a vault provider that fails after startup does not block those
calls.

### Interface domains (#1208)

Design #1026 §2 and §3 with decisions D2, D3 and D4. Four owner rows join the
inventory through the next chained exact-prefix step
(`ownership.introduce_interface_domains_sync`): it runs only on the exact
post-#1199 set, inserts each row as its legacy owner (epoch 1, fixed legacy
digest, `ready`) with one `runtime_composition_domain_introduced` audit event
(`introduced_by: "1208"`), and changes no existing row. An older binary rejects
the new rows, so the step is forward-only.

| Domain | Bundle | Owner rule | Routes |
| --- | --- | --- | --- |
| `seraph.python-host.v1` | `seraph-trust` | pinned (`trust.TRUST_SERVICES`), never in the manifest | none: the provider-worker host |
| `seraph.settings.v1` | `seraph-cockpit` | proof-gated boot cutover; never closed by its owner row | `/api/settings/*`, `/api/user/*`, `/api/vault/*` |
| `seraph.http.v1` | `seraph-cockpit` | proof-gated boot cutover, after settings | every other `create_app` route |
| `seraph.websocket.v1` | `seraph-cockpit` | proof-gated boot cutover, after HTTP | `/ws/chat`, `/ws/work-board/events` |

**Proof-gated cutover (#1211).** Boot cuts an interface over only when this boot's
running plugin tree proves its plugin (`cutover.PROOF_GATED_DOMAINS`, like the
#1025 scheduler and dispatch domains); without that proof, or with a profile that
does not compose the plugin (`headless`), the domain stays on the legacy owner. The
interfaces used to be operator-only, because a crashed Cordis child could close the
cockpit while the worker kept running (review B1 on #1351). The tree now runs in the
supervisor, and a worker whose Cordis session is lost or fenced, or whose channel to
the tree had to close, stops with exit 77, so the whole tree restarts.
A boot that ends blocked is different: its session ended in order (a required plugin
did not start, or a provider report or activation failed), or it never opened one (the
Node or package check failed), so the worker keeps serving rather than restarting in a
loop. A required plugin that does not start answers the hello with `blocked`; Cordis
reports `required_plugin_start_failed`. A tree that ends before it ever answered a hello
(a plugin that fails to load, or a tree the supervisor could not start) did not start
either: Cordis reports `plugin_tree_not_started`. Management,
settings and the repair routes stay up. An interface already cut over to Cordis
answers `cordis_boot_proof_missing` until a start proves the tree again, or until the
operator rolls it back with `POST /api/runtime/composition/domains/{domain}/owner`
(`target: legacy`; WebSocket, then HTTP, then settings).
A caller that goes away during a Cordis call (a closed WebSocket, a cancelled turn)
does not end the session either: the call's native callbacks are still served, so its
effects are recorded with their real outcome, and its reply is read and dropped. Only a
session lost before that reply leaves the outcome unknown.
The capability seams and the observer and channel adapters follow the same rule.

**Provider column (D2).** `runtime_composition_states.provider` (`python` or
`node`) records where a domain's implementation runs. `init_db` adds it to an
existing table with `DEFAULT 'python'` before any inventory step. It is checked
against `ownership.DOMAIN_PROVIDERS` (a row naming another provider fails the
inventory closed) but never enters `owner_kind`, the dependency vector or a
binding digest, so no in-flight or Unknown job's predicate changes. Every row is
`python` today; the composition dump and `interface_runtime` show it.

**Cordis plugins.** `runtime/cordis/src/plugins/python_host`, `settings`,
`http` and `websocket` are readiness-only facades, like dispatch: no method,
timer, store or execution. They are required plugins in `profile.json`.

**The gate.** `runtime_plugins.interfaces.InterfaceDomainMiddleware` sits
inside authentication (so it knows whether an operator was admitted) and CORS.
The lifespan attaches `interface_gate` last,
after the boot cutover and the lifecycle domains. A domain is active when the
booted profile selects `seraph-cockpit`, its row is `ready` (an entirely
unseeded inventory counts as its legacy owners, the rule chat and guardian
status already use; a missing row in a seeded inventory blocks), and for a
`cordis` owner the running child proves its plugin digest on that very request. A
blocked HTTP route answers:

```json
{"detail": {"code": "<reason>", "automatic_retry": false, "recovery_action": "<action>",
            "domain": "seraph.http.v1", "state": "blocked", "recovery": "<operator fix>"}}
```

This is the shared typed 503 (`auth.middleware.typed_unavailable_body`) the
state gate also uses; a state-gate block keeps its three original fields. A
request no operator was admitted for (a non-`/api` path, paired-edge ingress)
gets the bare `{"code": "interface_unavailable", "automatic_retry": false,
"recovery_action": "sign_in_for_details"}` with no domain, state or fix. A
blocked WebSocket is accepted and then closed with 1013 and the generic reason
`interface_blocked` (a close before accept reaches a browser as a bare HTTP
403; the handshake is not yet authenticated, so the reason names no state).

**Settings are never closed by their owner row (D3).** Every `/api/settings/*`,
`/api/user/*` and `/api/vault/*` route, the effectful ones included (settings
writes, onboarding, vault key writes), keeps answering whatever the settings
owner row says (draining, blocked, Cordis-owned and unproven, or an unreadable
inventory); `interface_runtime` reports the domain `degraded` with the reason
and fix. Only a profile without `seraph-cockpit` closes them, and that check
wins over every owner-row and inventory reason.

Reasons: `interface_bundle_not_selected` (headless),
`interface_owner_draining`/`interface_owner_blocked`,
`cordis_boot_proof_missing`, `composition_dependency_missing`,
`composition_inventory_invalid` and `composition_inventory_unavailable`.
A process that never attaches the gate (host CLIs, a bare `create_app()`)
serves every route, as before.

**Open WebSockets close when their domain stops being served (#1352).** The
gate tracks every admitted `/ws/*` connection. When the WebSocket domain is no
longer served (a gate refresh that blocks it, or the drain of its owner
transition), each open socket is closed with the same 1013
`interface_blocked`, at its next receive: an idle socket at once (its pending
read is woken), a socket running a chat turn only after that turn sent its
final frame, so admitted work is never cut. The endpoint sees an ordinary
`websocket.disconnect` and runs its own disconnect path; frames it sends after
the close are not written. A client message that arrives on a socket whose
domain is no longer served is refused by that close and never processed; this
is also how a lost Cordis child is noticed on an open socket (at its next
message, since the gate keeps no timer).

**A live owner transition drains its domain first (#1353).** An operator
transition of an interface domain (`POST /api/runtime/composition/domains/<domain>/owner`)
first checks `expected_epoch` (a stale request is refused before anything
drains), then closes admission: new HTTP requests get the typed 503
`interface_owner_draining` (state `draining`, recovery `finish_owner_transition`),
new handshakes the 1013 close, and the domain's open sockets are asked to
close. It then waits until every request and socket admitted *before* it has
ended, and only then moves the owner row and refreshes the gate, so no request
that began under the old owner finishes after the switch. The draining block
stays until that refresh has read the new row, so nothing is admitted under the
old activation in between. Settings keep their
D3 floor: settings requests arriving during the drain are served (reported
`degraded`) and are not waited for. The wait has no timer; it ends on a real
signal: the last admitted request or socket ending (each bounded by its own
handler, a chat turn by its turn deadline), the operator's transition request
going away (`interface_drain_aborted`), or shutdown (`interface_drain_shutdown`,
the lifespan's `detach`). Either abort happens before the flip: the row is
unchanged, admission reopens and the API answers 409. A second transition of
the same domain while one drains answers 409 `composition_transition_in_progress`.
`interface_runtime.last_drain` reports each domain's last transition
(`transitioned`, `refused`, `failed` or `aborted`, the reason, and how many
admitted requests and sockets it waited for).

**Management stays reachable (D3).** `/health`, `/api/auth/*`,
`/api/runtime/status`, `/api/runtime/composition/*` and
`/api/runtime/maintenance*` are never gated, so status, sign-in, owner rollback
and maintenance work without any interface domain or provider key. Ownership
enrolment and recovery stay under `/api/auth/` on purpose: owner rollback needs
a stable ownership continuity. Only `/api/auth/ownership/recovery/<id>/fresh-work`,
which creates new WorkBoard triage intent, is an HTTP-domain route.

**Cockpit.** `apiFetch` reads a typed interface 503, and `useWebSocket` reads a
1013 `interface_blocked` close; both raise `seraph:interface-domain-blocked`.
`InterfaceDomainBlockBanner` renders each blocked interface with the server's
state, reason and fix until dismissed. A blocked WebSocket close is never
retried on a timer (#1352; the block says `automatic_retry: false`), neither by
live chat (`useWebSocket`) (the legacy `WorkBoardPanel` was removed in #1607): the banner's Reconnect, and its Dismiss, ask for exactly
one new connection each (the work board reconnects from a fresh snapshot), so
dismissing never leaves chat disconnected; a still blocked interface closes the
new connection again and shows the banner again. Any other close keeps its
bounded backoff reconnect. Even a *successful* WebSocket-domain owner
transition disconnects the open sockets (they were admitted under the old
owner): the cockpit shows the block and the operator reconnects with Reconnect
or Dismiss. Until the [legacy owner retirement](#legacy-owner-retirement-1211),
Settings → Diagnostics → Runtime host offers "Roll
interfaces back to legacy" for Cordis-owned interfaces, in WebSocket, HTTP,
settings order; in Settings → Diagnostics → Runtime host it reads the owner rows from
`/api/runtime/status` once on mount, so the button needs no manual refresh.

Since #1211 the Home read model starts only when the booted profile selects
`seraph-cockpit`, so `headless` never starts it. The saved observer, tool and
approval modes load in every profile, because they limit what any profile may do;
skipping them would switch to stricter modes the operator never chose.

A lost plugin tree, or a lost or fenced Cordis session, stops the worker (exit 77 or
76), so every open WebSocket closes with the process and the restart reopens them.

### Pure application factory (#1211)

`src.app:create_app()` only builds the application: routes, middleware and the
gates in front of them. Importing or calling it starts nothing: no workspace
lease, database, scheduler, service, Cordis child or background task.

The services start only in `src.runtime_plugins.application.compose_application`,
which two entry points enter:

- the managed worker (`managed_serving.serve_application`, under the #1210
  supervisor), for a full or management-only boot;
- the management-only server, `python -B -m src.runtime_plugins.management_serving
  --launcher local|host --host 127.0.0.1 --port PORT`, which `manage.sh` and
  `managed_entry.py --otherwise` start when the Cordis runtime is missing. It
  refuses to start (exit 64) unless the launcher set `SERAPH_MANAGEMENT_ONLY`,
  binds its listener before the application loads (exit 72 when the port is
  busy), and on SIGTERM or SIGINT stops serving and then shuts the composition
  down, releasing the lease last. A second SIGINT stops without waiting for
  open connections.

An application that was never composed, for example one a hand-run
`uvicorn src.app:create_app --factory` serves, answers every HTTP request with
`503` and `{"code": "application_not_composed", "automatic_retry": false,
"recovery_action": "start_with_manage_sh"}`, closes every WebSocket with 1013
and reason `application_not_composed`, and logs at startup how to start Seraph
(`./manage.sh -e dev local up`, `./manage.sh -e prod host up` or Compose).

The document service, which a router lifespan used to start, now starts inside
the composition (`api.documents.document_service_lifecycle`). The legacy
`backend/main.py` entry is removed.

### Managed entry (#1210)

`./manage.sh -e dev local up`, `./manage.sh -e prod host up|run` and both Compose
files start the backend the same way (#1026 §7 phase 2):

```text
launcher step (backend/managed_entry.py)  checks Node and the package, then becomes
  Node supervisor (runtime/cordis/dist/src/managed.js)   the PID in the PID file
    Python worker (src.runtime_plugins.worker)   the application, the owner lease, the port
      agent-command sandboxes
    Cordis plugin tree (runtime/cordis/dist/src/tree_process.js)   in a process group of its own
```

**Plugin tree (#1211).** The supervisor starts the Cordis plugin tree as its only other
child and hands it the other ends of two descriptors it gave the worker (socket pairs),
one per direction: descriptors 4 and 5 of the worker, 3 and 4 of the tree. The tree's stdin
is `/dev/null` and its stdout is the supervisor's stderr, so nothing a plugin prints (by
`console`, `process.stdout` or a raw write to descriptor 1) reaches the channel. A fenced
tree exits at once, so the worker sees its channel end without waiting for any cleanup. The
supervisor keeps no copy, so either side's exit is the other's end of input. The tree is
launched closed: the supervisor's own Node, one fixed program, no shell, the environment
`LANG` and `TZ`, `/` as its directory, and only stdio and the channel. It runs under Node's
permission model (`--permission`; `--experimental-permission` before Node 22.13): it may
read only its own package (and, on Linux, `/proc/self/fdinfo`) and may start no process or thread, load no addon and write no file. So no
plugin can hand the channel on, although Node cannot mark descriptors 3 and 4
close-on-exec. On Linux the tree closes any other descriptor it inherited (such as the start
lock of `host run`) before a plugin loads; Node cannot read descriptor flags on macOS, so
there a descriptor the supervisor inherited stays open in the tree too. The tree ignores
SIGTERM, SIGINT and SIGHUP: a stop that signals every process (`local down`) still stops the worker in order, and the tree ends with its channel
or the supervisor's SIGKILL. It inherits the supervisor's confinement (seccomp, AppArmor,
Seatbelt), as every child does. The frames, digests, nonces and fencing are the ones the old Cordis
child used; only the transport changed. The worker starts no tree; its only Node process
is the `node --version` check that the reviewed composition records. A boot is
one session on that channel: it starts with `bootstrap.hello` and ends with
`runtime.shutdown`, so the #1344 maintenance restart is a new hello on the same
channel. The hello names its composition by digest, and the tree composes the
booted profile's scope that has that digest; it reads no setting. The tree's
process holds the in-memory call data while a call runs, as the old child did (same
user, same platform protections).

**Environment.** The supervisor's environment is `LANG` and `TZ`, and it refuses to
start with any other name. The launcher step writes the backend's environment and
address into a pipe (the launch record). Node passes the pipe on without reading it;
the worker reads it after it has hardened itself, and closes it. So no setting or
secret is in Node's environment, arguments or memory, and on Linux other processes
of the same user cannot read the worker's environment either. Loader and interpreter variables
(`LD_*`, `DYLD_*`, `PYTHON*`, `NODE_OPTIONS`, ...) are never passed on.
`local up` passes the keys `.env.dev` defines, a small base (`PATH`, `HOME`, `USER`,
`LANG`, `TZ`, `TMPDIR`, `SSL_CERT_FILE`, `SSL_CERT_DIR`), the `CORDIS_NODE_PATH`,
`COMPOSITION_PROFILE` and `DEPLOYMENT_ENVIRONMENT` it used itself, and its own values. Other
variables of your shell do not reach the backend.

**Ready.** The worker binds its port before it loads the application, so a busy port
stops the start before the workspace is touched. It holds the workspace owner lease
in every environment, development included. When it serves, the supervisor writes
`pids/<name>.ready` with both PIDs. The launcher trusts that file only for the PID it
started. It needs it because `lsof` cannot see the ports of a hardened Linux process.

**Stop.** SIGTERM or SIGINT to the supervisor asks the worker for its orderly stop
and waits, with no deadline. A stop during startup waits for the startup to finish.
A second SIGINT kills the worker's process group. `host down --force` kills the
whole process tree and that group.
`host up` and `local up` ignore SIGHUP; in the foreground it stops Seraph like SIGTERM.

| What happens | Result |
| --- | --- |
| The worker exits or is killed | the rest of its process group and the plugin tree's group are killed; the supervisor exits with the worker's code, or 128 + signal. It never starts a second worker; systemd or you start again |
| The worker exits 0 without being asked | exit 71, so `Restart=on-failure` applies |
| The supervisor is killed outright | the worker notices, shuts down in order and releases the lease last; the plugin tree then sees its channel end and exits (a plugin blocking it is left to Compose or systemd, which kill the whole container or cgroup). A start before that is refused (73) |
| The plugin tree does not start (it ends before it ever answered a hello) | nothing restarts: the worker keeps serving with Cordis blocked (`plugin_tree_not_started`), as for a required plugin that does not start |
| The plugin tree fences its channel (a protocol error or a failed cleanup) | the tree exits at once. The worker sees its channel end, shuts down in order and exits 77; the supervisor exits 76 (`plugin_tree_lost`) |
| The plugin tree crashes after it served (a plugin throws outside any call, or the tree is killed) | the worker sees its channel end, shuts down in order and exits 77; the supervisor exits 76 (`plugin_tree_crashed`). A tree that exits cleanly ends only its channel: 76 (`plugin_tree_lost`) |
| The worker loses or fences its Cordis session (the channel ends, a frame is wrong, a call runs past its deadline), or has to close the channel because a session's shutdown could not be confirmed, admitted or not | the worker shuts down in order and exits 77 (`plugin_tree_lost`), and the supervisor exits 76; `Restart=on-failure` starts the whole tree again. A worker never keeps serving with its session lost; a boot that ends blocked is not a lost session (see Proof-gated cutover) |
| A second start on the same workspace | exit 73, the first one keeps running |
| The port is busy | exit 72 |
| The launch record is unusable | exit 67 |
| The supervisor is PID 1 | exit 64: containers need an init, which both Compose files set (`init: true`) |

**Composition.** The plugin tree composes only the bundles of the booted profile.
`headless` drops `seraph-cockpit` and `seraph-edge`, so the tree has no settings,
HTTP, WebSocket or observer plugin. `local` and `prod` drop nothing. Moving a domain
to Cordis is refused with `composition_bundle_not_selected` while the profile drops
it; moving it back to legacy still works until the
[legacy owner retirement](#legacy-owner-retirement-1211).

The plugin tree runs in its own process (`tree_process.ts`), in a process group of its
own. A plugin that blocks (a busy loop, or a native call that never returns) holds up only
the tree: its calls pass their deadlines, the worker's session fences and the worker stops
(exit 77). Whenever the worker exits, for any reason, the supervisor kills the tree's
group, reaps it and exits with the worker's code. On SIGTERM or SIGINT the supervisor
stops the worker in order first, so the same holds. The supervisor never stops the
worker because the tree ended: the worker reads its channel at all times, between sessions
too, so it notices at once and judges for itself. A tree that had served
and crashes or is killed is `plugin_tree_crashed` (exit 76), one that fenced its channel or
ended it cleanly is `plugin_tree_lost` (76); either way the worker sees its session end and
stops in order (77). A tree that ended without ever answering a hello did not start: the
worker keeps serving with Cordis blocked (`plugin_tree_not_started`), and the tree's own
error is on the supervisor's stderr. A tree that is alive but did not answer its first hello
in time is a lost session (77). Any boot that ends blocked logs
`Cordis blocked at boot: <reason>`. Only a
supervisor killed outright (SIGKILL) cannot clean up; the worker then sees parent loss,
and the tree sees the end of its channel and exits, unless a plugin is blocking it.
Compose and systemd kill the whole container or cgroup in that case.

**Limits.** Evidence is for Linux native
hosts, plus one manual start, stop and restart of both Compose backends on Docker
Desktop. There the production workspace was a Docker volume with an identity derived
inside Docker's VM: a Mac folder cannot pass the production mount check. Compose gives a
stop 90 seconds. Docker itself keeps a container's environment, and
its init process has it too. The development container no longer reloads on code
changes: run `./manage.sh -e dev restart backend-dev`.

### Management-only start (#1210)

Seraph's agent work needs the reviewed Cordis runtime: a supported Node and the
built `runtime/cordis` package. `./manage.sh -e dev local up` and
`./manage.sh -e prod host up|run` check both before they start the backend
(`cordis status`; only `local up` also tries a build). If the check names a reason,
the launcher prints it with the fix and sets `SERAPH_MANAGEMENT_ONLY=<reason>`. It
always sets that variable itself, so an env file cannot. Compose pins it empty:
the image carries its own runtime. A check that could not run, or a Node that
only answered slowly (`node_probe_unresponsive`), is checked once more by the
[managed entry](#managed-entry-1210), which waits for Node's answer with no time
limit. If the runtime is not available, that step starts the backend management-only and records the reason. A container whose
runtime is broken refuses to start and asks for a rebuilt image.

| In a management-only boot | Behaviour |
| --- | --- |
| Sign-in, `/health`, `/api/runtime/status`, composition and maintenance, consent withdrawal | work |
| `/api/settings/*`, `/api/user/*`, `/api/vault/*` | work, with no provider key |
| The settings routes that run work (`management_only.SETTINGS_WORK_ROUTES`: canary, embedding reindex, manual report, test email, onboarding starter) | typed 503 |
| Every other HTTP route | typed 503 `management_only_<reason>`, `recovery_action: restore_cordis_runtime` |
| WebSockets | accepted, then closed with 1013 `interface_blocked` |
| Scheduled work, dispatch, capability seams, observer and channel adapters, the Cordis child | never started |
| Retention jobs (`RETENTION_JOBS`) | run |
| Startup removal of stored reads of disconnected Google accounts | runs |
| Screen daemon and stdio proxy | not started by the launcher |

It is not the legacy composition (#1026 D3). Owner rows are not changed, and a
domain rolled back to the legacy owner does not run until the next full start. No
refresh or owner transition opens a blocked domain in this boot. The mode is
decided once at start and ends with a restart once the runtime is there.

The cockpit shows one banner with the reason and the fix. It cannot be dismissed;
Reload checks again after a restart. `local status` and `host status` print the
mode. When `local up` finds no Node, the cockpit's dev server cannot start either:
the backend then keeps running and the launcher says so. The native host serves the
built cockpit itself, so it needs no Node for that.

This mode runs without the managed entry: the launcher starts the server directly,
because there is no Node to supervise it. It holds the workspace owner lease like a full start. A Cordis child lost
after a full start keeps its per-domain blocks; it does not become management-only.

### Legacy owner retirement (#1211)

The last #1211 slice (#1026 §7 phase 3) ends the legacy owner as a target.

**Every domain is transferable or pinned (decision R1).** The nine domains that had
no manifest entry are settled. `seraph.inference.v1` is pinned to its Python owner
like the other trust services (`trust.TRUST_SERVICES`); its row never left the
legacy owner, so pinning changes no epoch. goals, memory, artifacts, capabilities,
research, source-extraction, conversation and connections join the cutover manifest
(`cutover.R1_DOMAINS`), proof-gated like the interfaces: boot moves each only when the
running plugin tree proves its plugin, and otherwise it keeps its legacy owner, the
same Python mechanism, ready. When boot moves goals, memory or artifacts, it asks the
facades again (`ProviderWorker.activate_facades`) so their providers serve under the
new owner in that boot.

**The retirement (decisions R2, R3).** It runs once per workspace, in two steps around
the boot cutover. Before the cutover, `cutover.prepare_legacy_retirement`:

1. Runs only in a process that holds the workspace owner lease (the managed entry,
   production). Elsewhere it reports `deferred` (`composition_owner_lease_missing`).
2. Refuses if an operator rolled any manifest domain back to legacy
   (`refused`, `legacy_retirement_domains_rolled_back`); Seraph still starts.
   That install keeps its legacy path; Settings names the domains to cut over again,
   and the next start tries again.
3. Waits, with no backup, if a manifest domain the booted profile composes is still
   legacy and no plugin tree is running to prove it (`waiting`,
   `legacy_retirement_domains_not_cut_over`).
4. Otherwise takes a workspace backup through the state provider's in-process
   maintenance backup (the same `backup_workspace` archive the host CLI restores,
   published only once a restore accepts it), before this start moves any owner. A
   workspace with no stored secret gets its vault key first, as a production start
   creates it, because the backup refuses a root without one. If
   the backup fails or leaves no archive it reports `backup_failed` and changes
   nothing. When the backup refuses an entry the workspace does not declare (an
   agent's file tools may write one), the reason is
   `state_maintenance_backup_unknown_workspace_path` and the status's
   `unknown_path` names the workspace-relative entry; Settings says to move it out
   of the workspace or remove it. The refusal stays; the next start tries again. If the archive was written but the state provider did not reopen after
   it, the reason is `state_maintenance_resume_failed`: every session fails until a
   restart, as for any failed maintenance resume.

After the cutover, `cutover.run_legacy_retirement` retires only if the cutover step
ran without raising and, checked again in one composition writer, no manifest domain
is rolled back and every one the booted profile composes is Cordis-owned (a blocked
Cordis row counts). Then it raises the SQLite `user_version` from 900 to 901
(`LEGACY_RETIRED_SCHEMA`) and records one `runtime_composition_legacy_retired` audit
event with the backup path, its manifest digest and every owner row. If it does not
retire, it removes the unused archive of this start, so a waiting install does not
collect one per start, and reports `waiting` or `refused`. The backup's own
`runtime_state_maintenance` audit event still records that archive's digest; the
backend log names its removal.

v2026.12.2 and older refuse a workspace above 900 at start: their `manage.sh` guard
stops first ("Operator schema startup blocked: workspace requires the
principal-compatible runtime; ..."), and their backend itself refuses it ("workspace
requires a newer compatible runtime; restore backup for downgrade"). Going back to
them needs the pre-retirement backup. Restoring it gives a workspace at 900, which
the new release retires again at its next start.

**After it.** `POST /api/runtime/composition/domains/{domain}/owner` refuses
`target: "legacy"` with 409 `composition_legacy_retired` (recovery
`restore_pre_retirement_backup`), before any lifecycle drain starts;
`transition_domain` refuses it too, also inside its writer. Settings hides "Roll
chat back to legacy" and "Roll interfaces back to legacy" and shows the backup path.
Recovery texts that offer a rollback to legacy say it exists only until the
retirement. Rollback is a re-cut over to Cordis at a higher epoch, or the previous
release with the pre-retirement backup. A chat, guardian or WorkBoard draft owner row
that is still legacy after the retirement runs no in-process loop: it is a typed
block, `legacy_owner_retired`, whose fix is a restart (so boot moves it) or that
backup. Pinned rows keep `owner_kind = legacy` and their digest (D2).

`/api/runtime/status` and `GET /api/runtime/composition/domains` report
`legacy_retirement {state, reason, domains, backup_path}`; `state` is `pending`,
`deferred`, `refused`, `waiting`, `backup_failed` or `retired`. A retired workspace
reports `retired` from the database in any boot, management-only or lease-less
included. The `manage.sh` schema guard and `scripts/reset-node-pairing.py` accept 901.

### Browser capability seam (#1327)

ADR-036 §5 makes each `seraph-capabilities` seam a slice of its own. The browser
seam is the first; `runtime_plugins/capability_seams.py` is the generic part the
other seams reuse.

**Service definition.** One optional owner row, `seraph.browser.v1` (bundle
`seraph-capabilities`, provider `python`). Optional domains are introduced by
one additive, order-independent rule, `ownership.introduce_optional_domains_sync`
(run by `init_db` after the #1208 step): when every row decodes, the inventory
holds the complete post-#1208 base (`PRE_OPTIONAL_DOMAINS`) and every other row
is an optional domain, it inserts each missing domain of
`OPTIONAL_DOMAIN_INTRODUCTIONS` (`NOT EXISTS`) as its legacy owner with one
`runtime_composition_domain_introduced` event (`introduced_by` from that map,
`optional: true`). Any subset of optional rows converges to `DOMAINS` in one run,
and a second run adds nothing. A missing base row or an unknown row leaves the
inventory untouched and failing closed. Because the rule is additive, an
optional-domain row an operator deletes is re-added at the next boot as its
legacy owner (epoch 1), with a new introduction audit event. A later optional domain (another seam,
or an adapter domain like the #1209 observer and channel domains) only appends `domain: issue` to that
map. Mandatory or ordered domains keep the exact-prefix chain. Forward-only: a
downgrade after the row exists makes the older binary reject the whole
inventory (`composition_inventory_invalid`) until the newer binary runs again.
The Cordis plugin `runtime/cordis/src/plugins/browser` is a readiness-only facade
(no method, timer, store or execution), listed with `"required": false` in
`profile.json`, so the rest of the reviewed composition starts without it.

**Cutover.** The domain is in the #1019 manifest with no prerequisite and in
`cutover.PROOF_GATED_DOMAINS`, #1211: boot moves it only on its own proof. An operator transition
through `/api/runtime/composition/domains/seraph.browser.v1/owner` refreshes the
seam at once (`capability_seams.refresh_seam`).

**State model.** A seam is `unmanaged` (never attached: open, for host CLIs, a
bare `create_app()` and most tests), `attaching` (closed,
`capability_not_activated`; the lifespan enters it at its start with
`browser_seam.begin()`), `attached` (decided from the owner row) or
`detached` (closed, `runtime_stopped`). Attached, it is active when the booted
profile selects `seraph-capabilities`, the row is `ready` (an unseeded inventory
counts as its legacy owner), the provider started and, for a `cordis` owner, the
running child proves the plugin digest with the boot nonce the activation
recorded, checked on every use. `refresh` decides first and publishes the block
before it awaits any provider hook; the activation is published only after the
provider started. An invalid row blocks (`composition_inventory_invalid`) and
stops a running provider; a provider that fails to start or stop leaves the seam
blocked (`capability_provider_failed`), never on its previous activation, and the
operator transition still returns.

**Provider.** The lifespan attaches `browser_seam` after the interface domains
and detaches it after the Cordis host stops; these replace the former
`profiled_interaction_sessions.start/stop` lifespan steps. The provider is
`ProfiledInteractionSessions`: `stop` clears `started` before it snapshots the
open pages, and an `open` that registers afterwards closes its own page, so no
page outlives a stop. Activations, deactivations and blocks write
`runtime_capability_seam_activated`, `_deactivated` and `_blocked` audit events
with the domain, owner, epoch, composition digest and a SHA-256 of the boot
nonce. An attach failure is logged and never fails the lifespan.

**Consumers.** While the seam is not active:

| Consumer | Behaviour |
| --- | --- |
| `/api/browser/*`, `/api/capabilities/browser-interactions/*`, `/api/operator/browser-computer-use-control*` | `CapabilitySeamMiddleware` (inside the interface gate) answers the shared typed 503; an unauthenticated request gets only `capability_unavailable` |
| Exempt: `GET`/`DELETE /api/browser/downloads/{id}`, `GET .../jobs/cleanup-candidates`, `POST .../jobs/{id}/cleanup`, `POST .../jobs/{id}/close` | keep serving: data management and recovery |

**Admission, not interruption.** Like the repository, mail and GitHub seams,
the browser seam decides once, as the last step before the commit that admits
browser work, inside that commit's transaction where it has one. A refusal
spends nothing and is visible; admitted work runs to its end even if the seam
closes later, so the Chromium launch (`BrowserTaskRunner._launch_session`) no
longer asks the seam. Decisions use the module's own `CapabilitySeam`
(`browser_seam.available()`/`require()`/`admission_check()`), never the shared
registry.

| Browser work | Admitting commit | Refusal |
| --- | --- | --- |
| WorkBoard public browser task (`BrowserTaskRunner._admit`) | `browser_public_task` admission insert (`admit_job`'s `admission_authority_check`) | no root; the dispatcher discards the pending claim as proved absent and blocks the task with `browser_capability_unavailable` (retryable). A read-only pre-claim fast-fail in `_capability_preflight` blocks it before any attempt is spent |
| v2 routine browser leaf (`_admit_v2_browser_leaf`) | the same insert | an admission denial (`DurableJobAdmissionDenied`): the leaf's board child is settled as never admitted and the routine ends `blocked` with `browser_capability_unavailable`, never an unknown effect |
| Profiled interaction open | `browser_interact_v2` admission insert | 503 `browser_capability_unavailable`; no root, the staged lane witness is confirmed clean and the lane released |
| Public download (`run_download_request`) | the request record write, under the quarantine job lock (`DownloadQuarantine.begin_job(admit=...)`) | 503; no record, so the request key stays unused; no launch, lane released |
| Forgejo `prepare` | the native admission guard's last step | 503; no job (a write-free fast-fail before input staging comes first; exact replays are answered before it) |
| Forgejo `execute` | the writer that journals the original execution request, before the queue, the claim and the approval's consumption | 503; the job stays `accepted` and replayable, the approval approved, no lease or contact |
| Moltbook private Home `prepare` | the writer that binds the connection's active job | 503; no active job, root or staged input |
| Moltbook private Home `execute` | its one-attempt claim (`claim_job`'s last step before the claim update) | 503; no attempt or lease, the job stays queued, the lane is released |
| `browse_webpage`, `browser_session` open/snapshot | the tool's `get_capability_admission` hook: inside the approval's consuming transaction (`ApprovalTool`) or the last step before the call (`AuthorityTool`); an unwrapped call (evidence collection, a direct call) right before the browser starts | `BrowserCapabilityUnavailable` (or the `Error: browser capability is unavailable (<reason>).` string unwrapped) and an `integration_blocked` audit event, written by the wrapper after the refusal left the approval's consuming writer; the approval stays approved and unconsumed |
| General-task `browse_webpage` step (also as a routine's task leaf) | the child's first claim (`claim_job`, `browser_seam.hold_native_claim`, beside the MCP seam's hold) | the child stays queued with no attempt, lease or effect: a no-contact queued wait (`queued_wait_result`), continued once the seam serves; the admitted call runs under `admitted_task_call` |

Configuration that admits no work (Moltbook private consent, Forgejo form
profile activation) keeps its write-free entry check. Admitted Forgejo and
Moltbook work checks only production acceptance (`require_production`).

Reasons: `capability_bundle_not_selected`, `capability_not_activated`,
`runtime_stopped`, `capability_owner_draining`, `capability_owner_blocked`,
`capability_provider_failed`, `cordis_boot_proof_missing`,
`cordis_boot_nonce_changed`, `composition_dependency_missing`,
`composition_inventory_invalid` and `composition_inventory_unavailable`.
`/api/runtime/status` reports them under `capability_runtime.seams`.

The pinned transport's two-slot blocking lane is shared with research source
fetches, so the source inventory lists it as an exclusion, not a browser row.

**Adding a seam.** Append the domain to `OPTIONAL_DOMAIN_INTRODUCTIONS`,
`CAPABILITY_SEAM_DOMAINS` and `trust.DOMAIN_BUNDLES`, add a readiness-only
optional Cordis plugin, then `register_seam(CapabilitySeam(domain,
capability=..., route_prefixes=..., exempt_routes=..., activate=...,
deactivate=...))`, attach and detach it in the lifespan, and call
`evaluate()`/`require()` at the capability's admission and executors.

**Not yet built:** the browser provider stays in Python; a Cordis-owned seam is
not re-activated on a child restart (#1024's `provider.activate` handshake is not
extended); a live transition closes open profiled interactions as at shutdown;
the cockpit banner does not render browser blocks.
### Optional adapter interfaces (#1209)

A3.3 slice 6 (design #1026 §2 and §3). Two optional owner rows join the
inventory through the shared additive optional-domain rule
(`ownership.introduce_optional_domains_sync`, described under the browser
capability seam above): both are entries of `OPTIONAL_DOMAIN_INTRODUCTIONS`
(`"1209"`), so each missing row is inserted as its legacy owner (epoch 1, fixed
legacy digest, `ready`, provider `python`) with one
`runtime_composition_domain_introduced` audit event (`introduced_by: "1209"`,
`optional: true`), whichever optional rows already exist, and no existing row
changes. A deleted adapter row is re-added at the next boot. They are adapters,
not capability seams, so they are not in `CAPABILITY_SEAM_DOMAINS`. Like the
other steps it is forward-only.

| Domain | Bundle | Adapters | Routes and entry points |
| --- | --- | --- | --- |
| `seraph.observer.v1` | `seraph-edge` | `daemon_ingest`, `screenshot_folder` | `/api/observer/*`, `/api/context/selected-text/*`, paired-edge capture ingest `/api/nodes/edge/{heartbeat,upload,ingest}`; the screenshot-folder ingest and analysis jobs |
| `seraph.channels.v1` | `seraph-channels` | `telegram` | `/api/telegram/*` except status and consent withdrawal |

**Optional (`required: false`).** Both Cordis plugins
(`runtime/cordis/src/plugins/observer`, `channels`) are readiness-only facades
listed with `required: false` in `profile.json`: a child without them still
composes and is ready, and no core plugin depends on them. Both domains are in
the cutover manifest after the interfaces, with no prerequisites, and are
proof-gated (`cutover.PROOF_GATED_DOMAINS`, #1211): the boot cutover moves
them only on its own proof, and a lost plugin tree ends the worker too, so it can never take a core surface
down with them (the #1351 review lesson).

**Domain activation.** `runtime_plugins.adapters.AdapterGate`, attached by the
lifespan right after the interface gate, holds the same three conditions as
#1208: the booted profile selects the bundle, the owner row is `ready` (an
unseeded inventory counts as legacy), and a `cordis` owner's child proves the
plugin digest on every request and job. `AdapterDomainMiddleware` sits inside
the interface gate: an inactive domain answers the shared typed 503 on its own
routes only (authenticated callers get `domain`, `state`, `reason` and
`recovery`; the native daemon and every other unauthenticated caller get the
same bare `interface_unavailable` body as the #1208 gate, so they cannot tell
which gate answered), and the screenshot-folder jobs are refused. A refused
tick is recorded in the #1025 job status (`background_job_status`, source
`adapter`): a fault as `blocked` with its fix, whose one transition writes one
Activity entry, and a choice as `disabled`; nothing is logged per tick, and the
first admitted tick clears only that record. The lifespan marks the gate
pending before anything starts and attaches it right after the boot cutover,
before the scheduler and the lifecycle domains start; until then the
screenshot jobs are refused in the app process, and it is detached only after
the lifecycle stops. A profile without the bundle
(`headless` drops `seraph-edge`) is `inactive`, a choice; an owner or proof
failure is `degraded`, a fault with a fix (start Cordis, or roll the domain
back to legacy through `/api/runtime/composition`). Chat, settings, the
scheduler, the cockpit interfaces and every other route keep serving either
way. `/api/telegram/status` is never gated, and neither is any consent
withdrawal (`interfaces.is_consent_withdrawal`): `/api/telegram/revoke`,
`/api/telegram/consent/<boundary>/revoke`, `/api/nodes/pairings/revoke`,
`/clear` and `/expire`, and `POST /api/settings/screen-analysis/disable` (a
withdraw-only route; `PUT /api/settings/screen-analysis` can also turn it on, so
it stays gated), and disconnecting Gmail or Calendar (`DELETE
/api/capabilities/mail/connections/<id>`, `DELETE /api/calendar/connections/<id>`).
They are exempt from the #1208 interface gate too, `headless`
included: withdrawing consent never depends on a plugin. Granting consent is
never exempt.

**Consent.** An adapter is `active` only while its domain is active and its own
durable consent is current, read with the adapter's own rule and never
written:

| Adapter | Consent source | Inactive reasons |
| --- | --- | --- |
| `daemon_ingest` | the paired-edge pairing of the native daemon (extension state) | `adapter_consent_missing`, `_revoked`, `_expired` |
| `screenshot_folder` | the effective `seraph.scheduler.v1#screenshot_folder_ingest` row (disable-only; `SCREENSHOT_FOLDER_INGEST_ENABLED` is retired, #1339); **on by default**, so its "consent" is a default-on toggle the operator can turn off | `adapter_consent_disabled` |
| `telegram` | the Telegram pairing and its `telegram_transit` consent, as the transport reports them | `adapter_consent_missing`, `_revoked`, `_expired` |

Every source is durable, so a revocation keeps the adapter inactive across a
restart. A store that cannot be read makes only that adapter `degraded`
(`adapter_consent_unreadable`). In production only the screenshot-folder jobs
call `admit()` (domain and consent). Telegram and daemon consent are enforced
by the existing handlers, unchanged: daemon ingest authenticates each post
against its pairing, and the Telegram transport checks consent on every ingest
and delivery; for those two the gate decides the domain and reports consent.

**Status.** `/api/runtime/status` reports `adapter_runtime`: `managed`,
`degraded`, each domain (`required: false`, state, owner, epoch, provider,
reason, fix) and each adapter. Boot writes one `runtime_adapters_activated`
audit event. Settings → Diagnostics → Runtime host lists the adapters that
are not running with their fix; an optional adapter never raises the
cockpit-wide interface banner.

**Observer-owned runtime owners (#1360).** Three more `seraph.observer.v1`
owners have no consent of their own, so only the domain decides them
(`adapters.refuse_observer_owner`, through the module's own `adapter_gate`):

- `ContextManager.refresh`, for every caller (the lifespan's initial refresh,
  the guardian state, `/api/observer/*`, and the daily briefing, evening
  review, goal check and `calendar_scan` jobs). While the domain is not active
  it gathers no source and fails closed. Every stored snapshot, so every later
  `get_context()` read (delivery included), and the one it returns lose their
  observation-derived fields: time and day become `unknown`, and there are no
  events, current event, git activity, active project or screen content. They
  are marked `data_quality: stale` with
  `data_quality_reason: observer_inactive:<reason>`, and confidence is
  `degraded`. Operator and policy fields (the policy, interruption and capture
  modes, the attention budget, the user state, the scope's goals) are kept.
  `to_prompt_block()` says the observer is inactive. Chat and the jobs keep
  running without observations: `calendar_scan` skips with reason
  `observer_inactive`, and the briefing and evening review see no events.
  While blocked, nothing derives user-state transitions, so a bundle queued for
  the end of a blocked state is not delivered and the attention budget's daily
  reset does not run; both resume with the next admitted refresh. Screen
  context returns when the daemon next posts.
- `get_context()` also returns the neutral snapshot while the domain is
  blocked, before any blocked refresh has run. REST and WebSocket chat read it
  without refreshing, so they never see pre-block observations. This check is
  synchronous and in memory (the adapters module's own `adapter_gate`), and the
  read stores and writes nothing.
- The first admitted refresh after a block writes no observer transition
  episodes, because it compares against the neutral snapshot, so every
  difference is the block rather than an observed change. The next admitted
  refresh compares live data as before.
- The calendar context source `gather_calendar` returns no events, marked
  degraded. It also contacts Google only while the `seraph.calendar.v1` seam
  admits Calendar contact, checked through `calendar_seam.evaluate()` right
  before the fetch; a refused contact or a failed fetch makes the refreshed
  context `degraded` (`source_degraded:calendar`), and `calendar_scan` then
  skips as `calendar_unavailable`, not `no_upcoming_events`, and the daily
  briefing says the calendar is unavailable. An unreadable calendar alone never
  defers messages or lowers observer confidence (`decision_quality`); any other
  degraded source or a blocked observer still does. Goals belong to a scope, so
  a refresh that asks for none (startup and the scheduled jobs) leaves them out
  (`left_out`). That is expected: it changes neither `data_quality` nor
  confidence. Only the scheduled `strategist_tick` job may read all goals; its
  service id without the scheduler's principal is refused, and scoped goals are
  never written to memory episodes. Modes, the attention budget, screen content
  and daemon state have one source, the shared context, for every scope.
  A refused scope (`goal_scope_required`) or a failed goals read
  (`goal_read_failed`) is degraded. Event times
  without an offset are in `user_timezone`; all-day events never count as
  about to start.
- The lifespan's initial refresh now runs after the adapter gate and every
  capability seam have attached, just before the app serves, so it is decided
  rather than refused by a boot window.

Each refusal is recorded in `background_job_status` under
`observer:context_refresh` or `observer:calendar_context`: a fault as
`blocked` (source `adapter`, or `capability_seam` with
`calendar_capability_unavailable` for the calendar seam), with one Activity
entry per transition into it, and a profile without `seraph-edge` as
`disabled`. The next admitted run clears it. The boot windows (the adapter
gate pending, the calendar seam attaching) skip and record nothing.

Deliberately not gated, though owned by the domain:

- the screen retention job `screen_cleanup`. Everything it does deletes data
  that already exists (observations past retention, capture files past age or
  size), and deleting data never depends on a plugin. It runs whatever the
  domain's state; its audit receipt carries `observer_domain_block` when it ran
  while the domain was not active.
- the lifespan's `context_manager.use_saved_modes` step. It restores the
  operator's persisted interruption, capture, tool, MCP and approval modes.
  Skipping it would silently widen tool and MCP policy to `full`, so it always
  runs. If the profile cannot be read, `use_strictest_modes` sets tools `safe`,
  MCP `disabled`, approvals `high_risk`, interruption `focus` and capture
  `on_switch`. The mode settings routes then return a `reason`, which Settings
  shows, and the status bar too for tools, MCP and approvals. Every later successful profile read (a chat turn, a
  mode settings read, an admitted context refresh) restores the modes that were not
  changed meanwhile. A missing profile row is not a failure: it is created with
  the defaults.

**Queued messages and focus.** `deliver_queued_bundle` sends nothing in `focus`
mode. Queued messages go out when a meeting or other blocked state ends outside
focus, or when focus ends while the user is free and a cockpit or the daemon is
connected. Otherwise the release stays owed: a later refresh starts it once that
is so, also after a restart, and tries again only after a connection is made or
lost, or a try failed with an error. One delivery runs at a time.
A message that a scheduler job queues without a session, goal or user has no owner, so
it can go to the cockpit; an owner-bound one needs the daemon. An ambient state without
text is not queued. The queue's 24-hour expiry pauses in focus and starts again when
focus ends.

**Away and back.** `derive_state` returns `away` once the last activity is more
than 30 minutes old, and when a blocked state ends with no known activity. Only
activity ends `away`: an admitted REST or WebSocket chat message, an approval decision, a
created, changed or deleted goal, a change of the interruption, tool, MCP or approval
mode, or a daemon post with an `active_window`. The daemon sends one only after recent
input; if it cannot check for input it adds `user_present: false`, and the post does
not count. A refresh, a connection, a post with only screen text or
the end of a calendar event is not activity. A start sets `away`, so messages left
from the last run wait for the first activity. The daemon repeats an unchanged
window once per `--idle-timeout`, and at least every 10 minutes, while there is
input. An IDE in front means `deep_work` only until the user is idle for 30 minutes.
The queue's expiry also pauses while `away`, `in_meeting` or `deep_work`; when the user
is free again, the messages that expired meanwhile get another 24 hours. Scheduled
messages (the strategist's count as such), urgent ones (urgency 5) and those for which
learned feedback prefers native delivery skip this gate. That feedback includes the
daemon's receipt that it displayed a notification.

**Watchers and run failures.** The Gmail and Calendar watchers (governed mail
watches and the `calendar_scan` job) are by design not adapters of
`seraph.channels.v1`; their executors stay with the scheduler. Each governed Gmail watch occurrence is
admitted by the #1333 mail seam and each governed due-event observation by the
#1334 calendar seam, inside the transaction that reserves and claims the
occurrence (#1367, #1385; see the seam sections). A screenshot-folder scan that fails or can open or store no
image, or an analysis run in which no image could be analysed, reports that adapter
`degraded` in `adapter_runtime` with its fix until a later scan works or a screenshot
is analysed (`AdapterGate.record_run`); a missing folder reports it `inactive`. Audio observer
adapters do not exist yet.

### Documents capability seam (#1330)

ADR-036 §5. `seraph.documents.v1` is the second capability seam on the shared
#1327 pattern (`runtime_plugins.capability_seams`): an optional
`seraph-capabilities` domain that owns the local document runtime. Its row is
added by the additive optional-domain rule (`OPTIONAL_DOMAIN_INTRODUCTIONS`,
`introduced_by: "1330"`) as its legacy owner, audited, and changes no existing
row; an older binary rejects it (forward-only).

**Service definition, providers and consumers** (`runtime_plugins/documents.py`,
`register_seam(CapabilitySeam(...))`):

| Role | Provider (unchanged Python mechanism) | Consumer check |
| --- | --- | --- |
| `read` | `DocumentService.read`/`parse` and the confined read child | `documents.require()` inside the `read()` admitting writer, after `assert_capacity` and before the parser attempt, execution deadline, request digest, parser writer or channel reader slot are spent |
| `compare` | `document_compare_native.execute`, its supervisor and compare child; `document_compare_control.retry` | `require()` before the job is queued and again inside the claim writer, before the `document-capacity` checkpoint; `retry` refuses before any read or write and again in its writer, so its single allowance is never spent |
| `render` | `document_build_native.invoke`, the build child under the same supervisor | `DocumentBuildClaim` refuses inside the claim writer, after its last await and before any reservation (`DocumentBuildPreclaimHeld`: the child stays queued as a no-contact wait) |

**Admission semantics** (as the repository seam): the seam decides once, as
the last step before the commit that admits the work (a claim, a reservation, a
retry allowance), inside that transaction where there is one. Every refusal
comes before any spend and is never recorded as unknown; work past its
admitting commit runs to the end even if the seam closes later (Partial: admitted
work is not interrupted by a later seam loss).

The `document_prepare` and `document_build` descriptors stay stable whatever the
seam says, so no general task's tool-set digest changes and the build preview
keeps serving; `document_prepare` is a private readback that launches nothing.

`documents.require()` maps the shared `CapabilityUnavailable` onto the existing
`BoardError("documents_capability_unavailable", status_code=503)` with
`domain`, `state`, `reason` and `recovery_action`. The `/api/documents/*`
routes answer the shared typed 503 through `CapabilitySeamMiddleware`, except
every `GET`, `DELETE /builds/{id}`, `DELETE /sources/{id}` and the two
`POST /sources/{id}/reconcile*` routes (`EXEMPT_ROUTES`).

The seam has **no provider hook**: `DocumentService` stays started by the
`/documents` router lifespan, so recovery, reap, cleanup, readback and stop
never depend on the seam and losing it never strands or kills a child that
already runs. `DocumentService` registers itself while started
(`documents.provide`/`withdraw`) so the seam's `capability_runtime` entry
reports `roles` and `providers` (`read`, `upload_profile`), status only (a
failing `details` hook never breaks any seam's status). The startup
upload-profile probe belongs to that provider lifecycle and runs whatever the
seam says: it reads no document and launches no document child.
Authority stays with `seraph-trust` and the existing document owners: consent,
grants, fencing, at-most-once execution and the audit trail are unchanged.

**Activation** is the shared seam's: closed by `documents_seam.begin()` at the
lifespan's start, attached right after the browser seam under the booted
profile's bundles, refreshed on an operator transition of the domain, and
detached (`runtime_stopped`) at shutdown. A refresh publishes its block before
it awaits anything, so a refresh that raises (cancellation included) leaves the
seam closed (`capability_not_activated`). The boot cutover moves it only on
its own proof (`cutover.PROOF_GATED_DOMAINS`, #1211).

**Optional.** Nothing else depends on the domain or its plugin. The Cordis
plugin (`runtime/cordis/src/plugins/documents`) is readiness-only (no method,
timer, store or execution) and `required: false` in `profile.json`, so a
composition without it still starts.

### Sandbox, process and tool-package seam (#1329)

The third `seraph-capabilities` seam, built on the generic part above
(`runtime_plugins/sandbox_seam.py`).

**Service definition.** The optional owner row `seraph.sandbox.v1` (bundle
`seraph-capabilities`, provider `python`), introduced by the additive rule with
`introduced_by: "1329"` and listed after the #1209 observer and channel rows and the #1330 documents row
(the optional order is browser, observer, channels, documents, sandbox); the
readiness-only Cordis plugin
`runtime/cordis/src/plugins/sandbox`, `"required": false` in `profile.json`; an
proof-gated manifest entry with no prerequisite (#1211). It owns no route.

**Provider.** `ProcessRuntimeManager` (`run_command` through `run_owned_argv`,
`start_process`, both launched by `process_limit_bootstrap` into the OS
sandbox described in the next section) and the
tool-package controller (`tool_package_runner`, `tool_package_supervisor`). It
holds nothing until a consumer spawns, so the seam has no activate or deactivate
hook. The lifespan calls `sandbox_seam.begin()` next to the browser and documents
seams, attaches it after them and detaches it last.

**Consumers.** While the seam is not active:

| Consumer | Behaviour |
| --- | --- |
| Tool registry (`agent.factory`, `agent.specialists`) | `withhold_spawning_tools` drops `run_command`, `start_process` and `execute_code`; `list_processes`, `read_process_output` and `stop_process` stay |
| `ProcessRuntimeManager.run_command` (tool and capability-pack adapter) | `SandboxCapabilityUnavailable` after the OS sandbox posture and workspace view and before `run_owned_argv`, as the last step; the tool returns `Error: sandbox capability is unavailable (<reason>).` |
| `ProcessRuntimeManager.start_process` | the same refusal as the last step, after the posture and view and before the log file or the child exists |
| `execute_code` (#1366; HTTP code sandbox at `settings.sandbox_url`) | One seam check at the admitting point, declared as the tool's `get_capability_admission`: an approval-wrapped call is checked inside the approval's consuming transaction, so a refusal raises `SandboxCapabilityUnavailable` with the approval still approved and unconsumed; an authority-wrapped call is checked as the last step before the call; an unwrapped call (direct, or the legacy `shell_execute` alias) is checked in `run_sandboxed_code` right before the HTTP request and returns `Error: sandbox capability is unavailable (<reason>).` A refusal sends no request. An admitted call is marked in its invocation's admission scope, not asked again, and runs to the end even if the seam closes |
| WorkBoard capability preflight for tool packages | `sandbox_capability_unavailable` (a stable reason code) before claim |
| `tool_package_native.execute` | `ToolPackageBlocked(code="sandbox_capability_unavailable")` after admission and before the claim: the job stays queued with no reservation |
| `tool_package_runner.execute` | `SupervisorNotStarted` (the same code) before the supervisor `Popen`. After a claim, the native owner resolves it under the same lease and fence: the `tool_package_process` intent is marked not started, a `tool-package:cleanup` checkpoint with `launch_attempted: false` binds the reservation, and the job fails with `sandbox_capability_unavailable`. `cleanup_proven` accepts that proof only while no `tool-package:process` checkpoint exists, so package capacity is released |

Never gated: listing, reading, stopping and session cleanup of running
processes, and the supervisor's reap and cleanup readback. `run_owned_argv` is
not gated itself because the GitHub CLI reader (#1335) shares it.
`/api/runtime/status` reports the seam under `capability_runtime.seams`.

`execute_code` is a consumer although its provider is the snekbox HTTP service
rather than a local child: it runs arbitrary code with the same execution
authority as `run_command`, so a seam that is down must stop it as well (#1366).

**Not yet built:** the provider stays in Python, and the snekbox service itself
is not managed by the seam (it is started by the compose stack).

### Agent command OS sandbox (#1103)

`run_command` and `start_process` always run in a bubblewrap sandbox whose
workspace is a kernel-enforced view
([ADR-038](./decisions/038-agent-process-sandbox.md),
`backend/src/execution/process_isolation.py`). The launch is
`process_limit_bootstrap` → `bwrap` → guard → command. The command sees the
workspace like this:

- **DENIED state:** an unopenable placeholder. This covers `.vault-key`,
  `seraph.db` and its sidecars, `mcp-servers.json`, `stdio-proxies.json`,
  `google_calendar_token.json`, `artifacts/mail/private` and
  `.seraph-workspace-maintenance.lock`.
- **READ_ONLY state:** read-only. This covers `extensions/`,
  `extensions-state.json`, caches and derived state.
- **Read-only levels:** the workspace top level, `artifacts/` and
  `artifacts/mail/` are read-only, so commands cannot create, rename or
  delete entries there (for example `sed -i soul.md`, or `./out.txt` with
  `cwd` at the root). In-place writes to existing files work. A failed
  command that hit this gets a hint line.
- **Everything else:** subfolders such as `notes/`, `plans/` and projects are
  unchanged.

This holds whatever the script does: python and node file opens, `sed w`,
`sed -i` and shell redirection are refused by the kernel. The agent file
tools are unaffected.

Both tools run in their session's private **agent network**
([ADR-039](./decisions/039-agent-session-network.md), #1130 slices 1 and 2). Each
session gets one user and network namespace, created on its first command by
a small bubblewrap anchor and held by Seraph; launches with no session share
one unscoped network. Inside there is `lo`: a command reaches the
session's own `start_process` servers on `127.0.0.1`, but not Seraph's API,
other services on this computer, the desktop session (X11 and D-Bus abstract
sockets) or other sessions' network servers, and the host cannot reach the agent's servers
either (so they cannot be opened from the browser).

**Internet.** When `pasta` (package `passt`), `ip` (`iproute2`) and a usable
`/dev/net/tun` are present, each network also gets one `pasta` interface,
`seraph0`, attached to its anchor with fixed flags: no port forwarding in
either direction, IPv4 only, the synthetic address `192.0.2.2`. Commands then
reach the internet, but a fixed setup helper adds `prohibit` routes for
local, private, CGNAT (including Tailscale), link-local (cloud metadata
`169.254.169.254`) and multicast ranges and for each of this computer's own
addresses and local prefixes, so those are refused at once. IPv6 is off in
the agent network. The host's addresses are re-read at
each launch and the routes change only when they really changed. Commands
get their own `/etc/resolv.conf` naming pasta's DNS forward (`192.0.2.53`),
which reaches only this computer's own resolver. The approval says
"Internet: allowed. Blocked: your local network, cloud metadata addresses
and this computer's own addresses. Name lookups use this computer's DNS
resolver." Without those dependencies, or when pasta is refused at its
self-test, commands keep the private network with no internet and no name
server, never the host network, and the approval says "Internet: off.
Reason: ..." with the typed `agent_egress_unavailable:<reason>`
(`pasta_missing`, `pasta_unsupported`, `tun_unavailable`, `pasta_denied`,
`iproute_missing` or `probe_failed`), which `process_sandbox_report()`, the
native preflight's `process_sandbox` line and `host status` also show with
the remedy. `list_processes` shows `network: session_internet` or
`session_private`. Seraph never runs `sudo` and never changes host firewall,
sysctl or interfaces; `host build` does not install `passt`.

**Local services agent commands may reach (#1130 slice 3).** Off by default.
In Settings the operator can add a port on this computer's loopback (TCP or
UDP) or one host on the local network (a private or CGNAT IPv4 address; every
port of that host). A port entry is pasta's own forward (`-T`/`-U`): inside
the agent network `127.0.0.1:<port>` reaches the host's `127.0.0.1:<port>`
and no other port does, and no agent server can bind that port. A host entry
is a `/32` route through pasta, more specific than the blocked range. Seraph's
own listener ports (read from the running backend), `PROD_HOST_BACKEND_PORT`,
`LOCAL_BACKEND_PORT`, `LOCAL_FRONTEND_PORT` (passed by `./manage.sh`), and 80,
443, 2019, 3000, 3001, 5173 (the frontend dev servers proxy `/api` to Seraph),
8003 and 8004 are always refused, as are metadata, loopback, Tailscale's
`100.100.100.100`, public and this computer's own addresses as host entries;
when this computer's addresses cannot be read every host entry is out of
effect (`host_addresses_unreadable`). The
entries live in `agent-network-settings.json` in the workspace (optional
canonical state, read-only to agent tools and the sandbox view; there is no
agent tool for it), validated again at every read: an unreadable file means no
allow-list and `agent_network_allowlist_unreadable` in Settings, and a saved
entry that later collides with a Seraph port or this computer's address is
shown as not in effect with its reason. The allow-list is in effect only with
internet through pasta. The entries in effect are part of the posture digest
(`network_allowlist_sha256`), so a change invalidates earlier approvals, and
both tools' approvals add "You also allowed: 127.0.0.1:11434 (TCP) on this
computer; 192.168.1.50 on your local network (all ports)." A save that really
changes the list restarts pasta of every live session network at once (a
removed entry stops working for open connections too; every connection through
those networks' pasta is reset); a launch also restarts pasta of a network
built with another list. The list is read when the restart runs, so the later
of two quick saves wins. A failed restart leaves that network without pasta and
unused (rebuilt, or `agent_network_lost` while its commands run), never on the
older list. `GET`/`PUT
/api/settings/agent-network-allowlist` carry the saved and effective entries,
the inactive ones with reasons, the consent line and the refused ports.

The approval for both tools states this network;
the earlier notes about the shared host network are gone. A network is
released once none of its commands runs and its session has no registered
background process, and every command's in-sandbox guard checks that it is
in exactly its own session's network namespace. Unix sockets at a path in the
workspace are files, so they stay reachable across sessions. Session teardown
stops the session's network after its processes (an unproven stop fails a
fail-closed delete), workspace fences and shutdown stop every network, and
the networks die with the backend. If a network's anchor dies while the
backend runs, the next command rebuilds it when nothing runs in it, and is
refused with `process_isolation_unavailable:agent_network_lost` while a
background process of that network still runs (stop it, then run the command
again). A host where the network cannot be created blocks both tools with
`agent_network_unavailable` before any approval.
Every launch drops all capabilities. Outside the workspace a command sees
only read-only `/usr`, `/etc` and the command runtime, a fresh `/proc` and
`/dev`, a private `/tmp` and its own worker folder (every component of
the worker folder under the temp directory is checked to be a real
directory owned by Seraph's user before it is bound; anything else refuses
with `worker_root_unsafe`). Nothing is bound from
agent-writable state: a workspace `.venv` runs when its base interpreter is
the bound runtime, and other interpreters are absent. A stop, timeout, cancel or exit tears down the command's pid
namespace, so double-forked and `setsid` children cannot outlive it. Every
sandbox is forked from one long-lived launcher thread, so a background
process ends when stopped or when the backend process exits, never when the
tool call that started it returns. A signal death is reported as exit code
128 + signal. The per-process address-space limit is 8 GiB (it was 512 MiB,
under which `node` and `npm` could not start); it bounds virtual
reservations, not resident memory. A command inherits no backend descriptor
other than the ones its sandbox names, so it can never hold the workspace
owner lease.

The order of checks keeps the seam's contract: arguments, then the host
posture, then the launch fence, then the workspace view, and the
`seraph.sandbox.v1` seam last, right before the child exists. A refusal at
any step leaves no child, worker root or log file. For an approved call the
same checks run first as the tool's capability admission, inside the
approval's consuming transaction, so those refusals leave the approval
unconsumed; only a change between admission and launch (posture,
maintenance, a changed workspace entry) refuses after consumption. A launch
has no startup deadline: it ends on the guard's report or when bwrap and the
guard are gone. `run_command` interrupts it only with its own timeout or
cancellation; a `start_process` launch that never reports is ended by the
launch fence or its session's teardown. Teardown also reaches a launch of
that session that has not registered yet: one not yet forking refuses
before its fork; one already forking stops its own child, and the teardown
waits for that stop and reports its real outcome. Any error after the fork, in either tool, stops and reaps the
child before it propagates.

A top-level file is bound by inode at launch. If Seraph replaces it by rename
while a command runs, the command keeps the old file. Workspace restore,
recovery and rollback refuse new agent commands for the whole operation and
stop every process-tool child before the first root swap. Backend shutdown
does the same as its first provider-worker teardown step, before the
workspace owner lease is released.

On a host without the sandbox these tools return
`process_isolation_unavailable:<reason>` before any approval is created, and
there is no unprotected mode. The reasons include `platform_unsupported`
(Windows; decided without probing), `container_apparmor_profile_missing`
and `container_sandbox_denied:<host reason>` (a container without the shipped profiles, see
the Docker note below), `bwrap_missing`, `bwrap_unsupported`
(bubblewrap older than the flags it needs), `userns_denied` (for example
Ubuntu's AppArmor user-namespace restriction; the remedy names the
`bwrap-userns-restrict` profile), `openat2_unavailable`, `probe_failed`,
`probe_mismatch`, `runtime_root_unsafe` and `python_build_unsupported` (the
Python build lacks functions the sandbox needs, as some uv-managed Linux
builds do; rebuild `backend/.venv` with a system or python.org Python 3.12).
The backend logs the macOS,
Windows and `container_apparmor_profile_missing` cases once at startup. A launch is also blocked with
`workspace_view_unsafe:<reason>` when:
- a top-level symlink points outside the workspace;
- a DENIED file has another hard link;
- there are more than 512 entries at a level.

The approval binds the sandbox posture digest, so a posture change requires a
new approval (`process_isolation_posture_changed`).
`process_tools.process_sandbox_report()` returns the posture as data
(`status` is `ready` or the typed code, with its remedy) and never refuses;
the [native production](#native-host-production-1138) preflight and `host status` read it.

**Agent commands and Docker (#1135).** The Docker Compose backend runs agent
commands in the same bubblewrap sandbox as the native host (ADR-038,
Deployment posture). Its service runs as uid/gid 10001 with no capabilities,
`no-new-privileges`, `systempaths=unconfined` and the seccomp profile
`deploy/seccomp/seraph-backend.json` (Docker's default plus the namespace,
mount and agent-network `setns` calls bubblewrap needs). On a Docker host with
AppArmor, install the profile once (into `/etc/apparmor.d`, so it is loaded again at boot):

```bash
sudo deploy/apparmor/load.sh
```

It checks that the profile compiles before installing it, and drops the
`userns` rule on AppArmor 3. Run it again after updating Seraph or upgrading
the distribution's AppArmor. `manage.sh` then adds `docker-compose.<env>.apparmor.yaml`; while the profile
is not loaded it prints a warning, the backend still starts, and the two
tools return `process_isolation_unavailable:container_apparmor_profile_missing`.
Started without the shipped options (plain `docker run`), they return
`process_isolation_unavailable:container_sandbox_denied:<host reason>` (for
example `userns_denied`). Hosts without
AppArmor (Docker Desktop's VM) need no profile. Agent commands in the
container have no internet: the image has no pasta
(`agent_egress_unavailable:pasta_missing`). The Docker backend on a Mac
runs Linux in Docker Desktop's VM, so it uses this bubblewrap sandbox; the
native macOS install uses the Seatbelt sandbox instead (`run_command` only,
[#1129](https://github.com/seraph-quest/seraph/issues/1129)).

**Upgrading a Docker install to the non-root image.** Before every backend
start, Compose runs the one-shot `backend-<env>-ownership` service (root with
only `CAP_CHOWN` and `CAP_DAC_READ_SEARCH`, no network). It gives every entry
of the data and log mounts, and in production `/app/workspace-lifecycle`, to
10001:10001, so files written by the earlier root image stay writable. It
never follows a symlink or enters another filesystem, and it changes no mode,
content or inode, so the production bind identity is unchanged. If it fails,
the backend does not start; the production preflight also refuses with
`container_ownership_mismatch` when an entry is still foreign-owned. On the
host those directories now belong to uid 10001, as they belonged to root
before, so host-side maintenance commands still need the same privileges.
Docker Desktop's file sharing (macOS) records an owner only for entries
changed through it. A file the backend creates in a bind mount shows as
uid 10001 to the backend's later containers but as root to the root-run
ownership step, which therefore re-owns it at every start (harmless).
Named volumes and Linux bind mounts keep the owner. On Linux, a backend
started without Compose's ownership step (`docker restart` right after the
upgrade from the root image) meets the preflight's
`container_ownership_mismatch`; `./manage.sh -e <env> up` fixes it.

**macOS: the Seatbelt sandbox (#1129).** On macOS `run_command` runs under
`sandbox-exec` with a profile built for each launch
(`backend/src/execution/process_seatbelt.py`). The launch is
`process_limit_bootstrap` → a small supervisor
(`seatbelt_supervisor.py`) → `sandbox-exec` → guard → command. The posture
contract is the same as on Linux: the host is probed at the first command
inside a real Seatbelt launch, any failure returns
`process_isolation_unavailable:<reason>` before any approval (there is no
unsandboxed fallback), and the approval binds the posture digest. The
macOS reasons are `sandbox_exec_missing` and `seatbelt_api_unavailable`,
plus the shared `probe_failed`, `probe_mismatch` and `runtime_root_unsafe`.

`start_process` is refused on macOS with
`process_isolation_unavailable:macos_listeners_not_supported`, before any
approval. Seatbelt cannot keep a listening port on this computer only (a
rule for `localhost:<port>` also admits a bind on `0.0.0.0:<port>`, which
the local network can reach), so macOS commands cannot run servers yet. A
backend-owned forwarder from 127.0.0.1 to a Unix socket in the worker
folder is the planned follow-up.

- **Workspace view.** The same DENIED, READ_ONLY and read-only-level rules
  as on Linux, with the same errors: DENIED paths fail with `EACCES`,
  READ_ONLY paths and the levels with `EROFS`. Seatbelt checks the real file,
  so case variants (`.VAULT-KEY`), symlinks, `/.vol/<dev>/<ino>` paths and
  new hard links reach the same rule (a DENIED file read through any of them
  fails with `EACCES`). A DENIED file with another hard link blocks the
  launch, as on Linux.
- **Host files cannot be read.** Outside the workspace a command sees
  read-only system folders (`/usr` without `/usr/local`, `/System`, `/bin`,
  `/sbin`, `/etc`), the command runtime and its own worker folder. A runtime installed under your home folder is
  never granted as a whole folder: only the tool's own files, its libraries
  and the paths the runtime rules name. Everything else fails as if it did
  not exist (`ENOENT`) when read, listed, opened or `stat`ed. It can still
  test whether any host path it guesses exists, at any depth (`access`
  with `F_OK` and `statvfs` answer for hidden paths, and the folders above
  allowed paths answer `stat`), but it cannot read or list it. Naming a
  file by its inode or asking the system for a file's full path
  (`fsgetpath`, `openbyid_np`, `getattrlist`) is refused, and so is the
  hardware UUID (`gethostuuid`). There is no `/tmp`:
  `$TMPDIR` is the worker folder.
- **Workspace and runtime names created during a run.** Seatbelt checks
  paths live, so every protected name has its rule from the launch, present
  or not: a DENIED or READ_ONLY name the runtime creates while a command
  runs is denied or read-only at once. A level's entries also keep their
  file flags (`chflags` is refused).
- **Processes and hardware.** Listing processes, reading another
  process's information, arguments or environment, and `ps` are refused.
  A command can still learn whether a process ID exists and read its
  session and group IDs and priority (`getsid`, `getpgid`, `getpriority`),
  but nothing else about it. Only an allow-list of `sysctl` names (OS
  version, CPU and memory facts) can be read, and the IORegistry (serial
  number, hardware UUID) cannot; device class names are visible. It can signal only processes
  of its own sandbox and cannot start a nested sandbox.
- **Network: none.** Every IP bind, listen and connect fails with `EPERM`,
  loopback included, so commands cannot reach Seraph's API, other services
  on this computer or the internet, and cannot listen. The only sockets are
  Unix sockets inside the workspace or the command's worker folder.
- **Teardown.** Every launch has a token file that only its sandbox can see.
  Seraph finds the launch's processes by asking the system which processes
  may see the token, so a command that double-forks and calls `setsid` is
  still found. When the command exits, times out or is cancelled, the
  supervisor (and then Seraph) freezes the launch: it sends `SIGSTOP` to
  every running member and scans again until a full scan finds none still
  running, and none that was running at the listing has exited since (it
  may have forked first). A stopped process cannot fork, so a chain that
  keeps forking new processes is caught; the scan ends when nothing new
  appears, never after a count or a time. Then every member gets `SIGKILL`
  and none is continued; this repeats if a fork that was already in the
  kernel leaves a new member. (The one `SIGCONT` is for a process ID that
  stopped being a member between the check and the `SIGSTOP`, that is a
  reused ID of an unrelated process.)
  If a member cannot be stopped or one is left, the cleanup status is
  `unknown`. The supervisor also kills the launch if the backend dies, and
  token files a crashed backend left are removed (their processes killed
  first) at the next probe or full cleanup.
- **Limits.** These are known and stated in the approval where they matter:
  - no IP network and no `start_process` (above);
  - no memory limit (macOS refuses address-space limits); CPU time and file
    size limits apply;
  - `ls /` lists the top-level names, the mount points can be listed, and
    any host path can be tested for existence, though not read or listed;
  - `/System/Volumes` lists its volumes' top-level names; paths through it
    resolve to the same rules (a host file is still absent, a DENIED file
    still `EACCES`);
  - process IDs, their session and group IDs, and whether they are
    sandboxed can be tested;
  - `/dev/disk0` answers `EPERM` rather than `ENOENT`, so its existence
    shows (it cannot be opened);
  - top-level files are matched by path, not bound by inode: if Seraph
    replaces one by rename while a command runs, the command sees the new
    file under the same rule;
  - a command that daemonizes is ended with its launch: nothing a command
    starts outlives `run_command`, so a server it starts for later commands
    will not survive (and could not listen anyway);
  - `/usr/bin/sed` (BSD sed) has no `--sandbox`; its `w` and `r` files are
    confined by the view like any other open;
  - the Xcode shims in `/usr/bin` (`python3`, `clang`, `make`) cannot reach
    the developer tools from inside the sandbox; Seraph runs `git` and
    `python3` from the resolved runtime, and `uv venv` needs `--python`;
  - `sandbox-exec` is deprecated by Apple, though it works on current macOS
    (verified on macOS 26).

### Repository-work capability seam (#1328)

The fourth `seraph-capabilities` seam (after browser, documents and sandbox), built on the generic
`runtime_plugins/capability_seams.py` exactly as the browser seam above.

**Service definition.** One optional owner row, `seraph.repository.v1` (bundle
`seraph-capabilities`, provider `python`), introduced by the additive
optional-domain rule (`introduced_by: "1328"`). The Cordis plugin
`runtime/cordis/src/plugins/repository` is a readiness-only facade listed with
`"required": false`. The domain is in the #1019 manifest with no prerequisite
and proof-gated (`cutover.PROOF_GATED_DOMAINS`, #1211); an operator transition refreshes the
seam at once.

**Provider.** The retained Python repository runtime: `src/execution/repo_*`
(supervisor, isolation probe, sandbox and Node executors, original producer,
publication git), `src/workflows/repo_repair_source*` (iteration consent,
execution and recovery), `repo_repair` (proposals), `repo_repair_stop`,
`repo_publication` and the repo-change helpers in `src/api/workflows.py`. It has
no process-lifetime start or stop, so `repository_seam` has no provider hook.
The lifespan calls `repository_seam.begin()` after the browser, documents and
sandbox seams', attaches it after them (the #1331 MCP, #1333 mail and #1335
GitHub seams attach after it) and detaches it last in the inner shutdown step.
The optional-domain order is browser, observer, channels, documents, sandbox,
repository, external-adapters, mail, github.

**Admission, not interruption.** The seam decides whether new repository work
is admitted. Each owner checks it at entry and again as the last step before
the admitting commit, inside its transaction where it has one: the iteration's approval compare-and-set and the consent commit run it inside their own writer transaction; the repo-change and legacy repair resumes and publication `execute` run it immediately before an awaited `resume_approved_job` or `claim_job`, and WorkBoard recovery immediately before its awaited `queue_job`/`claim_job`, so those checks are not inside the commit's transaction. A refusal comes before any claim, reservation, approval use, provider
contact, process or GitHub write, and the work stays resumable. Work past its
admitting commit runs to its own end even if the seam closes later, so a lost
seam never spends an approval, quarantines a lane, holds capacity or leaves
`unknown_external_effect`.

**Consumers.** While the seam is not active (`repository_unavailable()`):

| Consumer | Behaviour |
| --- | --- |
| `/api/workflows/repo-repair/*`, `/api/workflows/repo-change/*`, `/api/capabilities/github/repo-publication/*` | the shared typed 503 from `CapabilitySeamMiddleware` |
| Exempt: `GET` repo-repair `{id}` and `{id}/source-preview`, `POST` `{id}/source-recovery`; `GET` repo-change `{id}`, `POST` `{id}/cancel`, `{id}/retry`, `{id}/recover`; `GET` publication `jobs/{id}`, `jobs/{id}/patch`, `repairs/{id}/jobs`, `POST` `jobs/{id}/cancel`, `jobs/{id}/reconcile`, `jobs/{id}/close-capacity` | keep serving: inspection, data management and recovery |
| `repository_work` tool availability (`task_adapters._repository_work_block_reason`) | not offered (`repository_capability_unavailable`) |
| General Task creation and planning with `repository_work` | `BoardError("repository_capability_unavailable", 503)`, no job or contact |
| Native repository child (`general_task_native._repository_route_blocked`, now `repository_work_block()`) | blocked before its claim, `provider_contact_state: not_started` |
| WorkBoard `engineering.repo-repair.v1` | admission: blocked, no root. A linked root is decided right before each claim (the link-and-claim step and linked-attempt recovery): it waits queued and untouched, then the same root and approval re-dispatch once the seam returns |
| WorkBoard `engineering.repo-change.v1` | blocked before the preview admits a job |
| `grant_repository_iteration_consent` | `RepoRepairError("repository_capability_unavailable", 503)` at entry and inside the consent writer, before the callback-start intent |
| `execute_repository_iteration` | the same error at entry, before the child wait is woken, before the lane is reserved and inside the approval compare-and-set's writer: the approval stays unconsumed and no process intent is written |
| `_run_repo_change_after_approval`, the legacy `/repo-repair/{id}/resume` | 503 at entry and right before `resume_approved_job` consumes the approval |
| `RepoPublicationService.prepare` / `.execute` | `PublicationError("repository_capability_unavailable", 503)` at entry; `execute` also right before the approval is consumed and right before its claim |
| `run_native_software_engineering_fixture` | a blocked receipt before any workspace |
| `RootlessDockerRepoSandbox.execute_job` (rootless, rootful), `LocalRepoRepairExecutor.execute_job`, `NodeRepoRepairExecutor.execute_job` | a job without `repository_seam_admitted` gets `RepositoryCapabilityRefused` (terminal status `blocked`, phase `admitted`, before any container, stage or supervisor); a repo-change records it as `blocked` with `retry_or_cancel`. Every current owner admits its jobs |

`repository_work_block()` checks the seam first and then the #1184 NEAR TEE
route block, so it replaces the route block where repository Tasks are run.

**Not yet built:** the provider stays in Python; a Cordis-owned seam is not
re-activated on a child restart; the seam gates admission only, so work past
its admitting commit (a claimed WorkBoard root, a committed iteration intent, a
claimed publication, and an already-running repair root whose lease expired,
which recovery re-enters while the seam is down) is not interrupted by a later
seam loss; a check just before an awaited commit rather than inside its
transaction leaves a window of that one await; the cockpit does not render
repository blocks.

### MCP external-adapter seam (#1331)

ADR-036 §5. `seraph.external-adapters.v1` is the MCP capability seam on the
shared #1327 pattern: an optional `seraph-capabilities` domain whose row is
added by the additive optional-domain rule (`introduced_by: "1331"`) as its
legacy owner, audited, changing no existing row. MCP servers stay in ADR-026's
external-adapter trust tier: the seam decides only whether a new MCP connection
or call is admitted now; consent, grants, approvals, the job ledger and audit
stay with `seraph-trust` and the existing owners.

**Provider** (`runtime_plugins/external_adapters.py`): the unchanged Python
`MCPManager` in two roles, `connect` (endpoint policy, credential resolution,
session handshake) and `call` (a tool call through the existing approval,
audit and secret-ref wrappers). The lifespan still loads `mcp-servers.json` and
the provider-worker shutdown still disconnects every client; the seam has no
activate or deactivate hook.

**Admission points.** The seam decides once, as the last step before the commit
that admits the work, inside that transaction where there is one:

| Work | Admission point | Refusal |
| --- | --- | --- |
| MCP call, no approval (chat, specialists, workflows) | `ApprovalTool`/`AuthorityTool` (`is_mcp`), right before the call crosses the wrapper | `MCPCapabilityUnavailable` (a `PermissionError`, code `mcp_capability_unavailable`); the tool is never called |
| MCP call with an approval | inside `approval_repository.consume_approved` (`admit=`), after its last await and before the approved → consumed update | the approval stays approved and unconsumed |
| WorkBoard general-task `mcp:` step | inside `claim_job`'s `BEGIN IMMEDIATE` writer, after its last await and before the claim update, fresh children only (`hold_native_claim`) | `MCPPreclaimHeld` rolls back; the child stays queued with no attempt, fence, lease or effect and the interpreter returns a no-contact queued wait, which the dispatcher continues later |
| New MCP session (`MCPManager.connect`) | at its start, before endpoint policy or credential resolution; the method is synchronous, so no transition interleaves | status `blocked` with the fix, a `blocked` integration event (none while the seam is merely not yet activated at boot), and the server is deferred |
| Connection tests (`POST /api/mcp/servers/{name}/test`, extension connector test) | right before the probe client is created (defence in depth behind the route gate for the MCP test; the only gate for the extension connector test) | the shared typed 503 body |
| Source evidence read of a managed MCP connector (`collect_source_evidence`, `/api/capabilities/source-evidence`) | `require()` right before its MCP call | `MCPCapabilityUnavailable`; the route answers the typed 503 |
| Source mutation of a managed MCP connector (`execute_source_mutation`) | its declared `get_capability_admission` hook, which `ApprovalTool` runs inside `consume_approved` | the approval stays approved and unconsumed; no mutation |

A tool that reaches a gated capability through an adapter declares
`get_capability_admission(arguments)`; `ApprovalTool`/`AuthorityTool` find it
through the wrapper chain and run it at the same point as the MCP check. While
the seam is closed the source inventory reports a managed MCP connector's
operations not executable (`capability_unavailable`), and the capability
overview (`_mcp_status_list`) reports enabled servers as `blocked` with
`capability_unavailable`. A workflow step that calls an MCP tool is admitted at
its wrapper like a chat call, step by step: a seam that closes mid-run fails
that step cleanly (no approval spent, no contact).

An admitted source mutation executes the plan its admission resolved: a seam
that closes after the approval was consumed never re-decides it into a no-op.
That plan is carried only in the wrapper invocation's own admission scope
(`tools.approval.admission_scope`, fresh per `ApprovalTool`/`AuthorityTool`
call and discarded when it ends), so a plan admitted for a call that never ran
can never be executed by a later call.

Work past its admitting commit runs to the end: a WorkBoard MCP step claimed
while the seam served still waits for its approval, consumes it and calls the
server after a later seam loss (`admitted_task_call` marks it so the wrappers do
not decide again).

**Sessions.** Closing the seam never disconnects an existing MCP session: an
admitted call may be in flight on it, and cutting it would leave an unknown
external effect. Nothing new is admitted on it while closed. Servers whose
connection was refused are kept in a deferred list (removed when the server is
disconnected, disabled or removed) and connected in order as soon as a refresh
or attach leaves the seam active (`ExternalAdaptersSeam.refresh`), or when a
later `evaluate` finds the seam open with servers still deferred (for example a
Cordis child that proves its plugin again without a refresh): that schedules
one drain on the event loop the seam attached on, never inside the evaluating
caller's own frame, transaction or thread (like any loop callback it may run
while another coroutine's transaction is open), and never on a timer. The handshakes run synchronously on
the event loop, as `load_config` and the `/api/mcp` add, update and token routes
already do (`MCPManager` state is loop-owned and unlocked). An extension
lifecycle rollback while the seam is closed keeps every live session the
snapshot holds (the same client) and defers a captured client that is gone,
restoring the deferred list with the rest of the snapshot. At boot the
lifespan calls `external_adapters_seam.begin()` before `load_config`, so every
enabled server is deferred without contact or audit and connected when the seam
attaches, after browser, documents, sandbox and repository (only the #1333
mail, #1334 calendar and #1335 GitHub seams attach after it). It is detached in
the services' outer shutdown step after the #1335 GitHub seam and before the
mail and calendar seams. Its
`begin()` is the only one that runs earlier than the others, because it must
precede `load_config`. The optional-domain order is browser, observer,
channels, documents, sandbox, repository, external-adapters, mail, calendar.

**Tool lists.** While the seam is not active the agent (`agent.factory`) and
specialist (`agent.specialists`) tool lists offer no MCP tool and no MCP
specialist. The WorkBoard task descriptors are not withheld (withholding them
after a claim would turn an admitted step into Unknown); the claim holds.

**Routes.** `/api/mcp/*` answers the shared typed 503 through
`CapabilitySeamMiddleware`, except `GET`, `POST /api/mcp/servers/validate`,
`PUT /api/mcp/servers/{name}` (disabling only disconnects; a reconnect an edit
triggers is deferred by `connect`) and `DELETE /api/mcp/servers/{name}`
(`EXEMPT_ROUTES`), none of which contacts a server. `/api/runtime/status` lists the seam under `capability_runtime.seams`
with `roles` and the configured, connected and deferred server counts.

**Optional.** The boot cutover moves the domain only on its own proof
(`cutover.PROOF_GATED_DOMAINS`, #1211); nothing else depends on it. The Cordis plugin
(`runtime/cordis/src/plugins/external_adapters`) is readiness-only and
`required: false` in `profile.json`.

### Mail capability seam (#1333)

ADR-036 §5. `seraph.mail.v1` is the mail capability seam on the shared #1327
pattern (`runtime_plugins.capability_seams`): an optional `seraph-capabilities`
domain that admits new mail work. Its row is added by the additive
optional-domain rule (`OPTIONAL_DOMAIN_INTRODUCTIONS`, `introduced_by: "1333"`,
after external-adapters; only the #1334 calendar row follows it) as its legacy owner, audited, and changes no
existing row. `seraph.connections.v1` keeps only the connection and credential
references and its own sync service.

**Service definition, providers and consumers** (`runtime_plugins/mail_seam.py`):

| Role | Provider (unchanged Python mechanism) | Admission point |
| --- | --- | --- |
| `read` | `gmail_controls.run_mail_source_control` behind connection verify, label refresh, message scan and bound message read | inside the durable job's admission insert (`admit_job`'s `admission_authority_check`, after its last await); an exact replay is answered before it |
| `reply` | `mail_reply_runtime.verify_pair`, `preview`, `observe` | the same in-insert check in `mail_reply_runtime.admit` |
| `reply` (send) | `mail_reply_runtime.execute` | inside the send attempt's paused -> queued transition (`transition_job`'s `queue_authority_check`, after the writer's last await); a refusal leaves the reply paused, its approval unspent, with no lease or contact. Once queued, the pre-send reads, the send-once intent (`claim_intent`, which consumes the approval) and the POST run to the end. A write-free fast-fail at entry comes first |
| Cordis `gmail.read_message`, `gmail.send_reviewed_reply` | the same owners through `connections.invokeBoundAdapter` | inside the governed job's admission insert (`admit_service_job` -> `admit_job`'s `admission_authority_check`), after a write-free fast-fail at entry; the inner owner then runs as admitted work (`seam_admitted=True`) and never re-decides |

**Admission semantics** (as the repository and documents seams): the seam
decides once, as the last step before the commit that admits the work, inside
that transaction. In `admit_job` the `admission_authority_check` runs after the
read-only composition-binding validation (`validate_invocation`), so it is
strictly the last await before the insert (#1367). There is no separate mail outbox: the send-once intent is the
at-most-once record of a send, and nothing checks the seam between the queued
attempt, that intent and the Gmail POST. A refusal therefore never spends an approval, holds
capacity, quarantines anything or leaves an unknown external effect. Work past
its admitting commit runs to its end even if the seam closes later. A read-only
observation of an in-doubt send is new work, so it waits until the seam is
active again; the unknown effect stays recorded meanwhile.

An approved reply is queued only by that seam-admitted transition (#1386, as the
#1335 GitHub publication). The job ledger fails closed: `transition_job` refuses
a paused -> queued transition of a `mail_reply_send_v1` job that carries no
`queue_authority_check` (`SEAM_ADMITTED_SEND_KINDS`), before the deadline
rewrite, the lease or the approval is touched. The Cordis governed send, already
admitted, passes `mail_seam.already_admitted`, which never re-decides. The
generic workflow controls (`/api/workflows/runs/{id}/control`) refuse the kind
outright (`mail_reply_send_controls_required`); its own
`/api/capabilities/mail/reply-sends/*` routes execute, cancel and observe it.

A refused admission is a 503 `GmailReadError("mail_capability_unavailable")`
whose route detail also carries `domain`, `state` and `reason`
(`NativeServiceBlocked("mail_capability_unavailable")` for Cordis). The
`/api/capabilities/mail/*` routes answer the shared typed 503 through
`CapabilitySeamMiddleware`, except every `GET`, connection and reply-profile
setup and revocation, consent create/model-consent/revoke, the reply approval
decision and cancel, and the routes other domains own: reply draft tasks
(`seraph.dispatch.v1`), watches (`seraph.scheduler.v1`) and connection sync
(`seraph.connections.v1`) (`EXEMPT_ROUTES`). The Cordis send route also
fast-fails before it records the approval decision.

**Background owners (#1367).** Three owners in other domains read Gmail. Each
keeps its owner and is admitted by this seam at its own admitting commit, as
the last step before it (`mail_seam.admission_check`):

| Owner (domain) | Admitting commit | Refusal |
| --- | --- | --- |
| WorkBoard reply-draft preparation (`seraph.dispatch.v1`) | the `mail_reply_draft` job's admission insert; for a communications source, after its sealed reservation write in the same guard | Direct board path: the insert rolls back, the pending board claim is discarded as proved absent and the task is blocked (`block_kind` `capability`, reason `mail_capability_unavailable`, retryable); a read-only pre-claim readiness fast-fail keeps a closed seam from claiming an attempt at all. Communications path: a read-only fast-fail before publication makes a closed seam a plan question (`mail_capability_unavailable`, `review_source`) with nothing published. Residual race: if the seam closes after publication, the guard refuses (no job, lease, inference or contact), but the published source task is closed as `source_preparation_failed` with the seam code and a question naming its job id; the one-shot producer does not re-run that entry |
| Governed Gmail metadata watch scan (`seraph.scheduler.v1`) | the transaction that reserves and claims the occurrence and binds the scheduled run | no occurrence, claim or run binding is kept; the scheduled run ends `blocked` with `failure_code`, and the job's `background_job_status` row records the block (source `capability_seam`, one audit event per transition) until an admitted occurrence clears it |
| Gmail connection sync, `POST .../connections/{id}/sync` (`seraph.connections.v1`) | the sync root's admission insert | the typed 503 with `domain`, `state` and `reason`; no root, reservation or cursor change. `POST .../sync/items/{id}` only decrypts the stored page, so it stays with connections and is not gated |

Admitted work runs to its end whatever the seam says later, and an exact replay
is answered before the check. Not gated: the end-of-day report email (SMTP,
`seraph.scheduler.v1`). There are no mail agent tools, so no tool list
changes.

**Activation** is the shared seam's: no provider hook (the runtime has no
process-lifetime start or stop step), closed by `mail_seam.begin()` at the
lifespan's start (after the other seams' `begin()`, before the #1334 calendar
and #1335 GitHub seams'), attached after the #1331 MCP seam (only the calendar
and GitHub seams follow it) under the booted profile's bundles, refreshed on
an operator transition, and detached after the MCP seam (before the calendar
seam) in the services' outer shutdown step. The optional-domain order is
browser, observer, channels, documents, sandbox, repository,
external-adapters, mail, calendar, github. The boot
cutover moves it only on its own proof (`cutover.PROOF_GATED_DOMAINS`, #1211). The Cordis plugin
(`runtime/cordis/src/plugins/mail`) is readiness-only and `required: false`.
Authority stays with `seraph-trust`: consent, exact approvals, the send-once
intent, fencing and the audit trail are unchanged.

### Calendar capability seam (#1334)

ADR-036 §5. `seraph.calendar.v1` is the calendar capability seam on the shared
#1327 pattern (`runtime_plugins.capability_seams`): an optional
`seraph-capabilities` domain that admits new Calendar work. Its row is added by
the additive optional-domain rule (`OPTIONAL_DOMAIN_INTRODUCTIONS`,
`introduced_by: "1334"`, after mail; only the #1335 GitHub seam follows) as its legacy owner,
audited, and changes no existing row. `seraph.connections.v1` keeps only the
connection and credential references.

**Service definition, providers and consumers** (`runtime_plugins/calendar_seam.py`):

| Role | Provider (unchanged Python mechanism) | Admission point |
| --- | --- | --- |
| `control` | `calendar_controls.run_control` for `calendar_connection_verify` (`POST /api/calendar/connections/{id}/verify`) | inside the durable job's admission insert (`admit_job`'s `admission_authority_check`, after its last await); an exact replay is answered before it. Connection and consent revocation controls are local data management and are not gated |
| `read` | `api.calendar.read_consented_events` (`GET /api/calendar/connections/{id}/events`) | no admitting commit (a bounded read with no job, approval or lease): the route gate is its one check, before any provider contact |
| `read` (sync) | `ConnectionSyncService.synchronize` for the `calendar` provider (`POST /api/calendar/connections/{id}/sync`) | the same in-insert check on the sync root's admission; Gmail sync is admitted by the #1333 mail seam the same way (#1367) |
| `reschedule` | `calendar_reschedule_runtime.verify_pair`, `preview`, `observe` | the same in-insert check in `calendar_reschedule_runtime.admit` |
| `reschedule` (write) | `calendar_reschedule_runtime.execute` | inside the write attempt's paused -> queued transition (`transition_job`'s `queue_authority_check`, after the writer's last await); a refusal leaves the operation paused, its approval unspent, with no lease or contact. Once queued, the pre-write reads, the write-once intent (`claim_intent`, which consumes the approval) and the conditional PATCH run to the end. A write-free fast-fail at entry comes first |
| Cordis `calendar.read_events` | `read_consented_events` through `connections.invokeBoundAdapter` | inside the governed job's admission insert (`admit_service_job` -> `admit_job`'s `admission_authority_check`), after a write-free fast-fail at entry; the inner read then runs as admitted work and never re-decides |

**Admission semantics** (as the mail, repository and documents seams): the seam
decides once, as the last step before the commit that admits the work, inside
that transaction. Nothing checks the seam between the queued write attempt, its
write-once intent and the Google PATCH. A refusal therefore never spends an
approval, holds capacity, quarantines anything or leaves an unknown external
effect. Work past its admitting commit runs to its end even if the seam closes
later. A read-only observation of an in-doubt write is new work, so it waits
until the seam is active again; the unknown effect stays recorded meanwhile.

An approved reschedule write is queued only by that seam-admitted transition
(#1386, as the mail send): `transition_job` refuses a paused -> queued
transition of a `calendar_reschedule_v1` job that carries no
`queue_authority_check`, before the deadline rewrite, the lease or the approval
is touched, and the generic workflow controls refuse the kind outright
(`calendar_reschedule_controls_required`); its own
`/api/capabilities/calendar/reschedule/operations/*` routes execute, cancel and
observe it.

A refused admission is a 503
`CalendarCapabilityUnavailable("calendar_capability_unavailable")` (a
`CalendarControlError`) whose route detail also carries `domain`, `state` and
`reason` (`NativeServiceBlocked("calendar_capability_unavailable")` for Cordis).
The `/api/calendar/*` and `/api/capabilities/calendar/*` routes answer the
shared typed 503 through `CapabilitySeamMiddleware`, except every `GET` other
than the event-list read, connection and reschedule-profile setup and
revocation, read and reschedule consent create/revoke, the reschedule approval
decision and cancel, and the routes other domains own: meeting-prep and
reschedule tasks (`seraph.dispatch.v1`), calendar schedules
(`seraph.scheduler.v1`) and sync item reads and reconciliation
(`seraph.connections.v1`) (`EXEMPT_ROUTES`). `/api/governed-schedules` is not
under the seam's prefixes.

**Background owners (#1385).** The WorkBoard meeting-prep source read
(`seraph.dispatch.v1`) is admitted inside the `calendar_meeting_prep` job's
admission insert (after the communications reservation write for a
communications source). On the direct board path a refusal discards the pending
board claim as proved absent and blocks the task with
`calendar_capability_unavailable`, and a read-only pre-claim readiness
fast-fail keeps a closed seam from claiming an attempt. On the communications
path a fast-fail before publication makes a closed seam a plan question with
nothing published; a seam that closes after publication is refused in the
guard and closes that source as `source_preparation_failed` (not re-run). The governed due-event observation (`seraph.scheduler.v1`) is admitted
inside the transaction that reserves and claims its occurrence; a refusal keeps
no occurrence, claim or run binding, ends the scheduled run `blocked` and
records the job's `background_job_status` block (source `capability_seam`)
until an admitted occurrence clears it. `POST /api/calendar/prep` and
`POST /api/calendar/schedules` only create the task or schedule and stay
exempt; the work they start is decided at these commits.

The observer's calendar context source (`gather_calendar`, read by the
context refresh and so by the `calendar_scan` job) keeps its
`seraph.observer.v1` owner and, since #1360, also contacts Google only while
this seam admits it. It has no admitting commit, so the check right before the
fetch is its one check; a refusal returns no events and records
`calendar_capability_unavailable` under `observer:calendar_context` (source
`capability_seam`) until an admitted contact clears it. There are no calendar
agent tools, so no tool list changes.

**Activation** is the shared seam's: no provider hook (the runtime has no
process-lifetime start or stop step), closed by `calendar_seam.begin()` at the
lifespan's start (after the other seams' `begin()`, before the GitHub seam's),
attached after the #1333 mail seam (only the #1335 GitHub seam follows) under
the booted profile's bundles, refreshed on an operator transition, and
detached last, after the mail seam, in the services' outer shutdown step. The
optional-domain order is browser, observer, channels, documents, sandbox,
repository, external-adapters, mail, calendar, github. The boot cutover moves it
only on its own proof (`cutover.PROOF_GATED_DOMAINS`, #1211). The Cordis plugin
(`runtime/cordis/src/plugins/calendar`) is readiness-only and
`required: false`. Authority stays with `seraph-trust`: consent, exact
approvals, the write-once intent, fencing and the audit trail are unchanged.

### GitHub execution capability seam (#1335)

ADR-036 §5. `seraph.github.v1` is the GitHub execution capability seam on the
shared #1327 pattern (`runtime_plugins.capability_seams`): an optional
`seraph-capabilities` domain that admits new GitHub work. Its row is added by
the additive optional-domain rule (`OPTIONAL_DOMAIN_INTRODUCTIONS`,
`introduced_by: "1335"`, last in the optional order) as its legacy owner,
audited, and changes no existing row.

**Boundary.** GitHub execution is Seraph's own GitHub API and CLI work that is
not repository work. Not this seam, so nothing is gated twice:

- repository publication (`/api/capabilities/github/repo-publication/*`: branch,
  git objects and the ready PR) is repository work admitted only at the
  `seraph.repository.v1` points, although it reaches GitHub through the same
  follow-through transport (`request_repo_publication`) and re-reads its
  project-source item (`project_source_publication_binding`);
- MCP GitHub servers are external adapters (`seraph.external-adapters.v1`);
- the GitHub connection (`/api/capabilities/github/connection*`), its
  consent and revocation never contact GitHub and stay with trust and
  connections;
- Seraph has no GitHub webhook receiver and no GitHub sync service.

**Service definition, providers and consumers** (`runtime_plugins/github_seam.py`):

| Role | Provider (unchanged Python mechanism) | Admission point |
| --- | --- | --- |
| `activity` (collection) | `GitHubActivityService.collect_day` over `GhCliReader` (operator, manual-report and scheduled end-of-day triggers) | inside the run-row insert's session, immediately before the insert commits (nothing is awaited between); a refusal leaves no run row and starts no `gh` |
| `activity` (login check, enable) | `GitHubActivityService.check_gh_login`, `enable_source` (`gh --version`, `GET /user`) | at entry, before any `gh` starts and, for the enable, before its consent row; neither admits durable work |
| `source` | `ProjectSourceService.sync` and the item re-read of `prepare_response` | at entry, before the first GitHub read; a sync's snapshot is written only after its reads |
| `publication` (prepare) | `GitHubFollowthroughService.prepare` | inside the durable job's admission insert (`admit_job`'s `admission_authority_check`); an exact replay is answered before it. A refusal leaves no job, payload, approval or reservation |
| `publication` (execute) | `GitHubFollowthroughService.execute` | inside the approval-consuming awaiting_approval -> queued transition (`resume_approved_job`'s new `queue_authority_check`, in the same writer as `consume_approved_for_resume`); a refusal rolls the consumption back, leaving the approval approved and unspent with no lease, reservation, intent or contact. Once queued, the claim, reservation, intent, POST and readback run to the end |

Write-free fast-fails come first where a caller would otherwise admit its own
work around a refused publication: a WorkBoard `work.github-followthrough.v1`
task's first admission returns blocked (`github_capability_unavailable`,
`restore_github_capability`) with no root, and a guardian routine's publication
step is refused, read-only, before the parent is reclaimed, so a refusal writes
nothing and spends none of the parent's attempts; a recovery that only adopts an
already-admitted publication (an existing child whose prepared or adoption
checkpoint names an existing M3 job) is not refused. Child results carry the
typed `github_capability_unavailable` code. The in-transaction checks above
remain the race backstop for both.

A publication's approval is consumed only by that seam-admitted transition. The
job ledger fails closed: `transition_job` refuses an awaiting_approval -> queued
transition of a `github_followthrough_v1` job that carries no
`queue_authority_check`, before the approval is touched. The generic workflow
controls (`/api/workflows/runs/{id}/control`) refuse the kind outright
(`github_followthrough_controls_required`, as `forgejo_issue_title_v1`); its own
`/jobs/*` routes resume, cancel and reconcile it.

**Admission semantics** (as the repository and mail seams): work past its
admitting commit runs to its end even if the seam closes later; nothing asks
the seam between admission and the GitHub call. A refusal therefore never
spends an approval, holds a reservation, quarantines anything or leaves an
unknown external effect.

A refused admission is a 503 `github_capability_unavailable`
(`GitHubFollowthroughError` or `GitHubActivityError`) whose route detail also
carries `domain`, `state`, `reason` and `recovery_action`. The activity,
project-source, `/prepare` and `/jobs/*` routes answer the shared typed 503
through `CapabilitySeamMiddleware`, except every `GET`, the activity revoke and
other-identity stop, project-source findings and watch views (stored snapshots
only), and the follow-through cancel, capacity close and reconcile
(`EXEMPT_ROUTES`). The end-of-day report treats a refused collection as the
limitation `github_capability_unavailable` and reads stored rows.

**Activation** is the shared seam's: no provider hook, closed by
`github_seam.begin()` at the lifespan's start (after every earlier seam's
`begin()`), attached after the #1334 calendar seam (only the #1309 connectors
seam follows) under the booted profile's bundles, refreshed on an operator
transition, and detached in the services' outer shutdown step after the MCP,
mail and calendar seams (nested so each one still detaches if an earlier one
fails; the #1309 connectors seam detaches after it). The optional-domain order
is browser, observer, channels, documents, sandbox, repository,
external-adapters, mail, calendar, github, connectors. The boot cutover moves it
only on its own proof (`cutover.PROOF_GATED_DOMAINS`, #1211). The Cordis plugin
(`runtime/cordis/src/plugins/github`, service `seraphGitHub`) is readiness-only
and `required: false`. Authority stays with `seraph-trust`: consent, grants,
exact approvals, the durable job ledger and the audit trail are unchanged.

### Connector SDK seam (#1309)

ADR-036 §5, design on
[#1309](https://github.com/seraph-quest/seraph/issues/1309). Slice 1 adds only
the service definition and its composition checks; it reviews no connector
provider, gates no route and changes nothing for the operator.

- **Domain row:** `seraph.connectors.v1`, an optional `seraph-capabilities`
  capability seam added by the additive optional-domain rule
  (`introduced_by: "1309"`, last in the optional order, after github). One
  `CapabilitySeam` in `runtime_plugins/connectors_seam.py` with no route
  prefixes; `available()` is what a later admission check will use. It is
  begun, attached and detached last of the capability seams and moved by the
  boot cutover only on its own proof (`cutover.PROOF_GATED_DOMAINS`, #1211).
- **Cordis plugin:** `runtime/cordis/src/plugins/connectors` (service
  `seraphConnectors`), readiness-only and `required: false`. Its closed config
  is `{"providers": {<connector id>: <sha256 of its manifest>}}`; the reviewed
  profile composes `{}`.
- **Manifest:** `src/connectors/manifest.py` validates the closed
  `seraph-connector-manifest.v1` schema: closed auth kinds (`local_cli` only for
  `github`), every capability scope declared and every declared scope and
  auth method used, exact HTTPS egress host names (no wildcard, no IP literal
  in any notation since the top-level label must start with a letter, no
  `localhost`), free text without control, format or bidi-override
  characters, a closed data-class vocabulary
  (declared and used), closed grant selectors, and every send or write declares
  `effect: external_write`, `approval: exact`, `at_most_once: true` and a
  `readback` naming an `effect_readback` read. A manifest grants nothing.
  Reviewed manifest files live in the Cordis package (`connectors/<id>.json`,
  listed in `EXTRA_PLUGIN_FILES`), so the build receipt and the plugin digest
  cover them. `CONNECTOR_PROVIDERS` (mirrored in `contracts/connectors.ts`) is
  the closed reviewed registry; it is empty in slice 1.
- **Before boot:** `composition.validate_profile` refuses an unreviewed
  provider (`unknown connector provider`) and blocks a composed connector whose
  manifest is missing or outside the reviewed build files
  (`connector_manifest_missing`), breaks the schema
  (`connector_manifest_invalid`) or no longer matches its pinned digest
  (`connector_manifest_changed`). `profiles.compose_profile` accepts the patch
  row `seraph.connectors.v1#provider_<id>` (boolean, no env base layer) only for
  a reviewed connector that `profile.json` composes with a pinned digest. It
  refuses a row for an unreviewed connector with `connector_manifest_missing`,
  and one for a reviewed but uncomposed connector with
  `connector_provider_not_composed`, each with the row id.
- **Dump:** `./manage.sh -e dev composition dump` and
  `/api/runtime/composition/dump` carry a `connectors` block: id, manifest
  digest, the manifest state (the dump re-checks the pinned digest: `valid`,
  `changed`, `invalid` or `missing`, names shown only when `valid`), enabled
  and the layer that set it, capability ids, scopes and data classes. It never
  carries a connection id, account, vault key or token.

Slice 2 adds connections, the credential handle, connect and Disconnect, as
backend owners only. No provider is reviewed, no route or UI calls them, and
the existing Gmail, Calendar, GitHub and Forgejo connections are untouched, so
nothing changes for the operator yet.

- **Connection rows:** `ConnectorConnection` (`connector_connections`, owned by
  `seraph.connections.v1`, created additively by `init_db`'s `create_all`)
  holds references only: connector, manifest digest, auth method, account
  label, the scopes the provider granted, the vault key prefix
  (`connector/<connector_id>/<connection_id>`), a credential fingerprint, state
  (`preparing`, `ready`, `revoking`, `revoked`, `needs_reconnect`) and
  revision. Tokens and the PKCE code verifier live only in the vault.
  `connectors.connections.project` (and `ConnectionDirectory`) is the only
  projection; it never carries the vault key, fingerprint or login digest.
- **Binding:** `connectors.sdk.resolve_binding` builds a connector's
  binding from the booted composition only: reviewed, pinned by the booted
  profile, turned on (its `provider_<id>` row, else its reviewed default) and
  its manifest still matching the pinned digest. Disconnect resolves without
  the "turned on" check.
- **Connect (PKCE, S256):** `begin_connect` writes a `preparing` row bound to
  the operator session with only the sha256 of the one-time `state` value,
  stores the verifier in the vault and returns the authorize URL; it contacts
  nothing. `finish_connect` consumes the login once in one writer
  transaction whose last step is the connectors seam check
  (`connectors_seam.evaluate()`); a refusal consumes nothing and is recorded
  under `background_job_status` key `connector:<connector_id>` (source
  `capability_seam`). It then makes one token request, stores the tokens in
  the vault and marks the row `ready` after re-checking it. The login has no
  timer: it ends by use, `cancel_connect` or Disconnect. OAuth endpoint hosts
  must be the manifest's `authorize_host`/`token_host`; a revoke URL only when
  `revoke.supported`. The callback must be HTTPS (plain HTTP only on a
  loopback host), and the finish must name the same callback the login
  started with (`connector_redirect_mismatch`, nothing consumed).
- **Credential handle:** `connectors.credentials.CredentialHandle` is what a
  provider gets; it never exposes a vault key or token. Each `send` refuses
  any host outside the manifest `egress`, then re-checks the connection
  (`ready`, expected revision, manifest digest) and reads the credential in
  the same writer transaction (`BEGIN IMMEDIATE`; `VaultRepository.read_in`,
  which writes the vault access event in that transaction) before the one
  contact, so Disconnect's first commit lands wholly before or after an
  admission. A transport never follows redirects (a 3xx is returned as is),
  and signed headers never appear in a `repr`. A token is refreshed only when
  the provider's own `expires_in` has passed; a refused refresh sets
  `needs_reconnect`, unless another refresh rotated the credential first (the
  row's fingerprint or expiry moved, or the vault's refresh token is no
  longer the one this call sent), in which case this call re-admits once from
  the vault without asking the provider again. Refreshes of one connection are
  serialised in-process (a per-connection `asyncio.Lock`, held only while in
  use; a waiter re-admits and refreshes only if still due). There is no
  background refresh.
- **Disconnect:** one writer transaction moves the row to `revoking`
  (revision + 1) with audit `connector_connection_revoked`; from that commit
  the next call of any handle, including the next page of a read in
  progress, refuses with `connector_credential_revoked` before contact. Then
  every vault key under the connection is deleted, the provider is asked once
  to revoke when the manifest supports it (a failure, or a resumed Disconnect
  that no longer has the key, is reported in plain words), and the row ends
  `revoked` with audit
  `connector_connection_revoke_completed`. Calling Disconnect again on a
  revoked connection deletes any key still under it. `adopt_result` persists a read's
  result only while the connection is still `ready` at the admitted revision,
  else drops and purges it. Slice 3 adds grant revocation (step 1) and the
  evidence purge (step 3) below.
- `profiles.composed_connectors()` now reads the booted, validated
  composition (`ComposedProfile.connectors`) instead of re-reading
  `profile.json`; `compose_profile` reads and validates the pins once
  (`reviewed_connector_pins`). The manifest validator also refuses the
  multicast-DNS `local` top-level label.

Slice 3 adds read grants, the read runner and connector evidence, as backend
owners only (fakes only; no provider is reviewed, no route or UI calls them).

- **Grants:** `ConnectorGrant` (`connector_grants`, owned by
  `seraph.authority.v1`, `connectors.grants`) names one `kind: read`
  capability of one connection at its current revision, the selector values
  the operator picked and the "may send this text to the NEAR model" tick. A
  grant must name a value for every selector its capability declares (item
  selectors as distinct provider ids, `how_far_back` as whole days), so it can
  never mean "all"; it needs the capability's scopes when the provider
  reported its granted scopes. **No expiry**: it ends by `revoke_grant`, by
  Disconnect (every active grant of the connection is revoked in Disconnect's
  first transaction, counted in its audit row as `grants_revoked`) or when the
  connection revision moves. Creating and revoking are audited
  (`connector_grant_created`, `connector_grant_revoked`) and never seam-gated.
- **Read runner:** `connectors.runner.run_read` admits one durable job
  (`connector_read_v1`) through `durable_job_repository.admit_job`. Its
  `admission_authority_check` runs inside the admitting writer transaction:
  the composed binding (turned on, manifest unchanged), the connection
  (`ready`, expected revision, manifest digest), the grant (active, expected
  revision, this connection revision and capability), the requested selectors
  (a subset of the grant's), and, as the last step, the connectors seam
  (`connectors_seam.evaluate()`). Every refusal leaves no job, lease, session
  placeholder, evidence or contact; a seam refusal is recorded
  (`connector:<connector_id>`, source `capability_seam`). An exact replay of
  the same request key is answered from the ledger with no contact. The
  provider's `read` gets a `ReadContext` (grant snapshot, selectors, clock,
  credential handle). Before each provider call the handle renews the job
  lease and re-checks the grant next to the connection in its writer
  transaction, so a grant revoke or Disconnect stops the next page. Past
  admission the seam is not asked again.
- **Fence, not wall clock:** `connector_read_v1` is in the job runtime's
  `FENCED_LEASE_JOB_KINDS`. Its owner renews through `renew_fenced_lease`,
  which re-takes an expired lease while the job is still `running` under the
  same owner and fencing token, before every provider call, the adoption and
  the final transition. A slow provider therefore never drops a result. Boot
  recovery or another claim moves the fence, and the reader then stops before
  its next write (`connector_read_lease_lost`); the taker settles the job. The
  lease stays crash detection only. Every dropped result ends the job in a
  terminal state. Other job kinds keep their lease rules.
- **Evidence:** a read capability with `evidence` in its manifest stores its
  items as `ConnectorEvidence` (`connector_evidence`, `connectors.evidence`):
  exactly the manifest's provenance fields, the dedupe digest (unique per
  connection and capability, so re-reading adds no row), the data class, an
  HMAC of the text and the text, both under a per-connection data key kept in
  the vault under the connection's prefix (`evidence_key`). An item whose
  provenance names a selector dimension (for example its `channel`) must be
  inside the selectors the read was admitted for, else the whole result is
  refused (`how_far_back` is applied by the provider and not yet checked from
  provenance). A read of content (evidence, or a body-type data class) must
  declare an item selector in its manifest (`read_item_selector_required`).
  Rows are
  written only inside the job ledger's readback writer transaction
  (`record_readback`'s `readback_authority_check`), which re-checks the lease,
  connection and grant; a change since admission drops the result and fails
  the job with the refusal code. A capability without `evidence` returns its
  items to the caller and stores none.
- **Disconnect purges evidence text** (design question 14): step 2 deletes
  the connection's evidence data key with its other vault keys
  (crypto-shredding: ciphertext left in SQLite free pages or the WAL can no
  longer be read and the HMAC digests can no longer be confirmed); step 3
  sets `body_cipher` to NULL and `purged_at` on every evidence row of the
  connection; provenance and digests stay (`evidence_purged` in the
  completion audit). A resumed or repeated Disconnect purges again.
- **Vault access log:** the credential handle records its access-token read
  once per handle, that is once per admitted read job (its first page), not
  once per page (`VaultRepository.read_in(..., audit=False)` for later
  pages; a missing secret is always recorded). Every page still re-checks the
  rows.
- **Boot recovery settles a taken-over read `failed`** (slice 4, leftover of
  the slice 3 review): a `connector_read_v1` job is never resumed
  (`max_attempts=1`), so `recover_stale_jobs` / `recover_stale_job` end it
  `failed` (`stale_lease_connector_read_not_finished`) instead of `blocked`,
  and replaying its request key answers `failed`.

Slice 4 adds local drafts, exact approval, the send-once intent, the send and
its readback (`connectors.sender`), as backend owners only (fakes only; no
route or UI calls them).

- **Draft:** `create_draft` asks the provider's `draft` (pure, no contact) for
  the exact payload (only the send capability's `payload_fields`, JSON
  scalars, at most 64 KiB) and the selectors of the send's `effect_readback`
  read. One `connector_send_v1` job is admitted through `admit_job`; inside
  its writer transaction the check re-checks the binding, the connection and
  the readback grant (active at its revision, covering the readback
  selectors), seals the payload under the connection's data key (shredded by
  Disconnect), writes one `pending` `ApprovalRequest` (`connector.send`, no
  expiry) whose fingerprint binds the job, the payload digest, the capability,
  the connection and grant revisions and the manifest digest, and, last, asks
  the connectors seam. A refusal leaves no job, approval or key. The draft
  stays local (design question 11): the job waits `accepted`. Changing one
  character makes a new draft, digest and approval. `discard_draft` cancels
  it and denies its approval. Every payload field named like an item selector
  (`channel`, `label`, `conversation`, `calendar`, `repository`) must be one
  of the readback selectors, so a send can only target what the grant covers
  (`connector_payload_outside_grant`).
- **No blind approvals:** `draft_payload` decrypts a draft's exact payload for
  its owner. Approving a `connector.send` approval, through
  `approval_repository.resolve`, `resolve_exact` or the generic
  `POST /api/approvals/{id}/approve` (body `{"payload_digest": ...}`), needs
  the digest of that payload; without it the decision is refused
  (`connector_send_payload_digest_required`, or `..._mismatch`) and the
  approval stays pending. The Accounts surface (slice 5) shows the payload and
  passes its digest.
- **Admission of the send:** `send_draft` queues the job (accepted ->
  queued) with a `queue_authority_check` that re-checks the binding,
  connection, grant and the sealed payload's digest, consumes the approval
  (`approval_repository.consume_exact_in_session`), writes the send-once
  intent into the job's effect ledger (there is no outbox table, design
  question 5) and, last, asks the seam, all in one writer transaction. A
  refusal leaves the job `accepted`, the approval `approved` and unspent, no
  intent, lease, attempt or contact. `transition_job` refuses any queueing of
  `connector_send_v1` without such a check, `retry_job` refuses it, and the
  generic workflow controls answer 409 `connector_send_controls_required`.
- **One contact:** the job is claimed with a fenced lease
  (`FENCED_LEASE_JOB_KINDS` now also holds `connector_send_v1`). The provider's
  `send` gets a one-shot credential handle: right before the one request
  leaves, the handle's last writer transaction re-checks the connection, the
  grant and the job's fence and marks the intent `dispatched`. A Disconnect,
  grant revoke or takeover that commits first stops the contact (the job ends
  `failed`, intent `not_sent`). A clear `sent` receipt ends it `succeeded`, a
  clear `rejected` `failed`. Anything unclear after the request may have left
  ends it `unknown_external_effect` (effect `unknown`); it is never sent again.
  Concurrent `send_draft` calls make one claim and one contact; a job left
  `queued` by a crash before its claim is picked up by the next call.
- **Readback:** `readback_send` runs the manifest's `effect_readback` read
  once (`run_read`, key `send-readback:<job>`) with an `EffectProbe`; the
  provider answers `effect_observed`. If observed, the send job becomes
  `succeeded` inside the read's own adoption transaction; otherwise the
  observation is appended and the job stays `unknown_external_effect` for the
  operator. `send_draft` runs it once after an unknown outcome. No generic
  transition (cancel, fail, block) or `reconcile_external_effect` takes a
  send out of `unknown_external_effect`, so an uncertain send cannot be
  hidden. Slice 5 adds the only two other ways out, both the operator's:
  a fresh readback under a new key, and a recorded verdict (below).
- **Recovery:** a taken-over send whose intent was never `dispatched` made no
  contact and settles `failed` (`stale_lease_connector_send_not_contacted`,
  intent `not_sent`); a `dispatched` one settles `unknown_external_effect` and
  waits for its readback.
- **Disconnect** cancels every draft and queued send of the connection in its
  first transaction and denies their approvals unspent (`sends_cancelled` in
  its audit row).

Slice 5 adds the `/api/connectors/*` routes and the generic Accounts card. No
provider is reviewed yet, so the card list is empty and nothing changes for
the operator until one is (Slack is #1310).

- **Runtime table:** `connectors.runtime.CONNECTOR_RUNTIMES` is the closed,
  immutable table of each reviewed connector's provider object, OAuth
  endpoints and transport (empty). A connector with a manifest but no runtime
  entry can be listed and disconnected; connect, read and send refuse
  `connector_runtime_missing`.
- **Routes** (`src/api/connectors.py`, owner from the authenticated operator,
  never a body): `GET /api/connectors` (each reviewed connector's display
  name, scopes with their `why`, data classes, capabilities, whether it is on
  and which profile row decides it, and the owner's connections with their
  grants, reads and sends; never a vault key, fingerprint, login digest,
  token or payload); `POST /api/connectors/{id}/connect`;
  `POST /api/connectors/callback` (`{state, code}` finishes the login once,
  `{state, error}` ends it); `.../connections/{id}/cancel-connect`,
  `/disconnect`, `/grants`, `/reads`, `/drafts`; `.../grants/{id}/revoke`;
  `.../reads/{job}/cancel`; `GET .../sends/{job}` and `.../sends/{job}/send`,
  `/discard`, `/check-again`, `/verdict`. The callback URL is the request's
  allowed Origin plus `/connectors/callback`; the cockpit hands the provider's
  answer to the backend once and clears it from the address bar first.
  Connect, read, draft and send are admitted by the SDK as before, with the
  seam last inside their admitting transaction; the routes add no check of
  their own. Disconnect and grant revoke are consent withdrawals
  (`interfaces.is_consent_withdrawal`), served whatever an interface domain
  says.
- **Approval binds to what was shown:** there is no connector approve route.
  `GET /api/connectors/sends/{job}` returns the exact decrypted payload and its
  digest while the send waits for a decision; the card shows it and approves
  through the existing `POST /api/approvals/{id}/approve` with that
  `payload_digest`. The cockpit's generic approval list sends the operator to
  the card instead of approving a `connector.send` blind.
- **Unknown outcome:** the operator can **Check again** (`readback_send` with a
  fresh caller key, `send-readback:<job>:<key>`: a new admitted read, the
  same key replays) or say **It was sent** / **It was not sent**
  (`record_send_verdict`: only from `unknown_external_effect`, at the revision
  shown, one audited writer transaction, `connector_send_verdict_recorded`;
  `succeeded` or `failed` with the intent `not_sent`). Neither ever sends.
- **Stop a read:** `runner.cancel_read` cancels an unclaimed read outright and a
  running one under its current lease owner and fence, so the runner's next
  lease renewal (before every provider call and before adoption) is refused:
  the call in flight finishes, no further call is made, nothing is adopted,
  and the read answers `connector_read_cancelled`. Audited
  `connector_read_cancelled`.
- **Send targets:** a send or write capability must declare `target_fields`:
  payload fields named exactly like item grant selectors of its readback
  (`send_target_field_invalid`), and a payload field named like an item
  selector must be one (`send_target_field_undeclared`). Every target field
  must be present in the draft's payload and inside the grant
  (`connector_payload_outside_grant`), at draft and again at send admission.
- **Reconnect replaces only the connection it names:** the card's
  **Reconnect** sends `replaces_connection_id` to `/connect`; `begin_connect`
  refuses any id that is not the owner's own `ready` or `needs_reconnect`
  connection of this connector (`connector_connection_not_found`, nothing
  written) and binds it to the pending sign-in (`ConnectorConnection.replaces_connection_id`,
  added to existing databases by `_ensure_legacy_columns`). When that sign-in
  finishes, only that connection, if still `ready` or `needs_reconnect`, goes
  through the full Disconnect (actor `operator_reconnect`). A plain Connect
  replaces nothing, and nothing is matched by account label (two workspaces
  may share an email). The card lists every connection not yet revoked, each
  with its own Disconnect, including one stuck in `revoking`.
- **Disconnect needs no binding:** the local cut runs even when the connector
  is no longer composed or its manifest changed (its connections still show
  on the card); only the provider-side revoke is skipped, and the receipt
  says the provider may still list the app.
- **Change is all or nothing:**
  `POST /api/connectors/connections/{id}/grants/replace` revokes the named
  grants and creates the new ones in one writer transaction; the named grants
  must be exactly every active grant of the connection at its revision (a
  grant made meanwhile in another tab refuses the change), and any refusal
  changes nothing. **Stop reading** does not use it: it revokes each grant
  through the plain, never-gated revoke, so it works after an upgrade changed
  the manifest.
- **Nothing hidden in a payload:** payload strings pass an allowlist
  (`sender._text_refusal`), else `connector_draft_invalid`, or the more exact
  `connector_draft_carriage_return`, `connector_draft_not_normalized` or
  `connector_draft_look_alike`. Allowed: letters,
  numbers, punctuation and symbols, the plain space, tab and line feed (no
  carriage return), in NFC form only;
  combining marks only right after a letter or number, at most two in a row;
  U+FE0E/FE0F only right after a pictographic character, and U+FE0F after 0-9,
  `#` or `*` only when the keycap U+20E3 follows; the zero-width joiner only
  between two pictographic characters (the left one may carry one U+FE0F or a
  skin tone), at most seven parts; skin-tone modifiers only after a
  pictographic character; regional indicators only in pairs. Everything else
  is refused, including other spaces (no-break, em), every
  Default_Ignorable_Code_Point (Unicode 15.1 table in the code), U+16FE4,
  U+2D7F, U+1D159, the Hangul fillers, U+2800, controls and format
  characters, and a space or tab at the end of a line. Python has no
  Extended_Pictographic property, so a small documented range table stands
  in for it. Look-alike letters are refused too (#1423): a word that mixes
  Latin with Cyrillic, Armenian, Cherokee, Lisu, Canadian syllabics, Tifinagh
  or Osage letters or with Greek look-alikes; a word of only look-alikes from
  one of these scripts when no other word of that field shows the script is in
  use (so a one-word message such as "Ура!" is refused); Roman numeral
  characters, ligatures, mathematical alphanumerics and Latin look-alikes such
  as U+0251, U+0261, U+0269 and U+01C3, so text in the few Latin spellings that
  use those letters (Kabiye, Khoisan clicks) cannot be sent; and Coptic and
  other historic scripts altogether.
  Units such as kΩ and μm pass. Known residual, about 2 to 2.6
  bits per visible emoji: after a pictograph with no variation sequence, no
  selector, U+FE0E and U+FE0F look the same (about 1.6 bits), and an optional
  joiner between two emoji that do not form one glyph adds about one. Also a
  look-alike word in a text that really uses that script, characters that
  only resemble each other (l, I and 1; the micro sign and mu; dashes; quotes;
  full-width letters), and look-alikes outside the tables in the code.
  Address-like payload field names (`recipient`, `to`, `cc`, `bcc`, `email`,
  `user`, `thread`, any `*_id`) must be declared targets, which a manifest
  cannot do, so they are refused.
- **Unknown sends follow the owner:** listing a send, its state, "check
  again" and the verdict work from any session of the same principal, so a
  new sign-in never strands an unknown send. Reading the payload to approve
  it, approving, sending and discarding stay bound to the drafting session;
  in another session the card says where to act instead of offering them.
- **A late check is kept:** a "check again" readback that finishes after the
  operator's verdict is appended as a `readback` receipt
  (`after_settlement: true`) without changing the settled send, and the card
  shows it ("A later check found the message.").
- **Accounts card** (`AccountsConnectorCard.tsx`, the #1280 pattern): a status
  line and at most one button above the fold, the §6 copy: "Not connected." /
  **Connect Slack**; "Connected as nat@acme. Seraph can't read anything
  yet." / **Choose channels**; "Reading 3 channels." / **Change**; "Slack
  stopped accepting Seraph's key." / **Reconnect**; "Disconnecting…"; "Disconnected.
  Seraph deleted its key." / **Connect again** (or the plain "may still list
  the app" line when the provider-side revoke failed); "Off in this setup."
  Choosing asks the read and model consent sentences, one tick each. Sends
  waiting on the operator are listed in plain words, including plain "Not
  sent." lines for cancelled or refused sends. Details (closed) holds the
  account, each scope with its `why`, data classes in plain words, the
  profile row that turned it off, **Stop the read in progress** and
  **Disconnect**.

Slice 6 adds the MCP-backed connector card (design §5). The card is a view of
an installed MCP server, not a new path: its tools still run only through the
external-adapters seam (`seraph.external-adapters.v1`) with its endpoint
policy, approvals, secret-ref wrapper and audit.

- **Generated manifest:** `src/connectors/mcp_cards.py` generates a
  `provider_kind: mcp` manifest from the server's config entry and the tools
  it listed, and the closed validator checks it. An MCP manifest has its own
  shape: no egress (the endpoint policy owns the server's host, so a local
  server needs no egress rule), one `mcp_server` auth method with no scopes
  and no provider revoke, the data class `external_tool_data` only (a native
  manifest may not name it), and one capability per tool. It claims no
  readback, target field or grant selector. Nothing says what an MCP tool
  does, and the server's own word is not enough, so every generated
  capability is a `send` with `effect: external_write` and `approval:
  ask_every_time` (design question 13); the validator also accepts a `read`
  capability, which nothing writes today. Tool names map to distinct
  capability ids (`mcp_<server>.<tool>`, a numeric suffix on a clash). A
  name longer than 128 characters or with a control, format (bidi) or
  separator character, a name the server lists more than once (two tools
  that sanitise to the same name, such as `a-b` and `a_b`), or a name whose
  letters can pass for letters of another script (a confusable name, such as
  a Cyrillic а drawn like the Latin a, #1553 carry-over), is left off the
  card; the card says how many tools it left off and why. Server and tool
  descriptions and input schemas never reach the card or the manifest. The
  manifest is never a reviewed provider: a composed connector whose manifest
  is not `native` is refused with `connector_manifest_invalid`.
- **Adding a server:** **Add an MCP server** on Settings → Accounts (a name
  and a URL) is the cockpit's way to add one, and the add form on the MCP
  servers card in Extensions uses the same install route (a token typed there
  goes to the vault through `POST /api/mcp/servers/{name}/token`).
  `POST /api/connectors/mcp` checks the MCP endpoint policy and adds the server
  turned off with an empty allow list: no grant, approval or vault row, no
  connection and no change to the agent's tools. `POST /api/mcp/servers` stays
  as it was, for compatibility with scripts and older clients; no cockpit form
  calls it. Connector packages add their servers as before.
- **Routes:** `GET /api/connectors/mcp` lists one card per installed server.
  `POST /api/connectors/mcp/{name}/turn-on` connects through
  `MCPManager.connect` (its own seam admission) and allows nothing;
  `.../tools` replaces the allow list with tools the card shows;
  `.../check-again` reconnects. Each change is recorded as an
  `mcp_connector_card` integration event. A server its package manages
  answers `mcp_server_packaged` and is changed through its package.
- **Allow list:** a server with `allowed_tools` in its entry (every server
  added, turned on or given tools through the card) exposes only those tools,
  and none whose name it lists twice or whose letters can pass for letters of
  another script, to the agent, specialists, workflows and
  WorkBoard (`MCPManager.get_server_tools` and `get_tools`). Every one of them
  asks first, every time, whatever the approval mode, and a tool taken off the
  list is refused at its very next call, even in a turn that already holds it
  (`ApprovalTool` and `AuthorityTool` read the current entry on each call;
  `MCPToolNotAllowed`). Every edit that changes the stored list bumps a
  persisted revision (`allowed_tools_revision` in the entry, so it survives
  restarts; a URL change that empties the list is such an edit, saving the same
  list again is not), and the Permissions view shows the allow list with it
  (#1553). Changing the server's URL (`PUT
  /api/mcp/servers/{name}`) empties its allow list, recorded as an
  `allow_list_reset` event, because another URL is another server. A server
  without the key keeps every tool and its approval behaviour, as before.
- **Card** (`McpConnectorCard.tsx`): "Installed. It can't do anything until you
  allow it." / **Turn on**; "Connected. No tools allowed yet." / **Choose
  tools**; "2 tools allowed. Sends always ask you first." / **Change**; "The
  server isn't answering. Nothing was sent." / **Check again**; "Off in this
  setup." when the external-adapters seam holds the server back. Choosing
  lists every tool the card shows with "asks you first, every time". For a
  server added before this card (it still offers every tool), the count
  includes tools the card can't show, the line says "Sends ask you first when
  approvals are on.", and before **Turn on** or **Change** takes it over the
  card says that from then on only the tools picked there are available and
  each asks first. A packaged server's card has no button. Details (closed)
  says the tools run only through the MCP settings, approvals and audit log,
  names the managing package, counts the tools listed and allowed, and says
  how many were left off and why.

The migration of Gmail, Calendar, GitHub and Forgejo onto the SDK is
**Planned**; the written plan is the
[connector SDK migration plan](./connector-sdk-migration-plan.md).

### Scheduler and dispatcher lifecycle (#1025)

Two runtime domains own a lifecycle, not a store: `seraph.scheduler.v1` (the
timers of system jobs, user cron jobs and governed schedules) and
`seraph.dispatch.v1` (the WorkBoard dispatcher loop and its live-worker
registry). `seraph.tasks.v1` stays the Python-hosted job ledger every method
depends on; the dispatcher has its own domain so a dispatch owner change never
bumps the tasks epoch. `runtime_plugins/lifecycle.py` activates the retained
Python provider of a domain (the one `AsyncIOScheduler` and
`WorkBoardDispatcher.run_pass`) only while its owner row is `ready` at epoch E
and, for a `cordis` owner, the admitting host proves exactly that domain's
reviewed plugin digest in this boot. The legacy owner uses the same path with
no Cordis precondition. Each activation writes a `runtime_lifecycle_activated`
audit event; a second activation in the same process is a no-op. The Cordis
`seraph.scheduler.v1` plugin remains the forward-only scheduler facade and the
new `seraph.dispatch.v1` plugin is a readiness-only facade (no methods, timers,
store or execution). Neither starts a timer or executes work, and the existing
stores (`ScheduledJob`/`ScheduledJobRun`, governed occurrences,
`WorkflowRunState`, `WorkBoardTask`/`WorkBoardAttempt`) stay the only queues.

Startup order: provider worker, services, Cordis host start, boot owner
cutover (manifest order ends with the scheduler, then dispatch, whose
prerequisite is the scheduler), then the scheduler instance is built, user
cron jobs are synced, and both domains activate. Unlike the #1019/#1020
domains, these two are cut over at boot only when this boot's reviewed child is
admitting and proves the domain's plugin digest; otherwise they stay on the
legacy owner (the identical Python mechanism), `ready` and unmarked
(`deferred` / `cordis_boot_proof_missing`), and a later proven boot cuts them
over once. An operator rollback stays sticky. Once a domain is Cordis-owned,
losing the child blocks it with the host's fix and there is no automatic legacy
fallback; the recovery text names the operator rollback route (dispatch before
scheduler).

Every job registered by `init_scheduler` and every `user_cron:*` job is gated by
a closed classification: `work_board_dispatch` by dispatch, the other system
jobs and user cron jobs (including `run_source_watch`) by the scheduler.
Retention and cleanup jobs (`screen_cleanup`, `cordis_mail_retention`) are
exempt and keep running while a domain is blocked
or Cordis is missing. An unclassified system job is refused at registration.
Timers keep their phase: a tick whose domain is not active returns at entry
(before the background-inference toggle, any admission or contact) and records
a visible block, rather than the scheduler being paused and resumed; an
`EVENT_JOB_MISSED` listener records `skipped / missed_fire`. A non-active
domain is re-evaluated on a gated tick at most every 5 s, so a restarted host
or a finished transition resumes work without a restart. The
`seraph.scheduler.v1#enabled` row set to `false` shows the scheduler domain as `disabled`, never `blocked`, with no notification.

Fences: a tick carries its activation in a context variable, and its durable
effects re-check the exact ready owner (`domain_ready` `EXISTS` on
`runtime_composition_states`) inside their own transaction: the
`ScheduledJobRun` insert, governed `reserve_occurrence` and
`claim_occurrence`, and WorkBoard `promote_task_ready`, `claim_ready_task` and
`block_ready_task`. `run_pass` checks at each mutating step boundary and also
runs each maintenance step (inbox expiry and repair, review-window expiry,
NEAR finance recovery, attempt and linked reconciliation, linked pipeline
recovery, expired repository roots) under `lifecycle.fenced_step`: every
session the step opens through `get_session` re-checks the owner row inside
its own transaction right before commit when it wrote anything (a
`before_commit` commit guard from `db.engine.commit_guard`), while the
transaction holds SQLite's writer lock, so a step whose owner moved commits
nothing. Work a step spawns inherits the guard. A moved row refuses with
`composition_dependency_changed` before any contact.
API and manual writes outside a tick are not gated. API launches that enter the
live-worker registry (research recovery, document comparison retry) refuse
with `dispatch_owner_not_active` while dispatch is not active.

Deactivation closes admission first, then drains in-flight work within the
original bounds (scheduler wrappers 120 s; WorkBoard attempts
`MAX_RUNTIME_SECONDS` plus a 30 s settlement window). An attempt still live
past that bound goes through `WorkBoardDispatcher.drain_attempt_past_bound`,
which runs the operator cancel's own stop sequence (`_stop_attempt_tree`:
cancel-intent checkpoint, the capability's cleanup hook, `cancel_job_tree`) and
its tree readback (the re-read root and every returned descendant; an
uncertain external effect or a live row is never cancelled). Unresolved effects
stay unknown, never forced or retried. A scheduler wrapper that
owns no attempt is cancelled and awaited (its durable work keeps its lease).
`runtime_lifecycle_quiesced` is audited only when nothing is alive and every
cleanup is proven; otherwise `runtime_lifecycle_drain_unknown` names the
unknown attempts, the domain stays blocked (`*_drain_cleanup_unknown`) while a
cancelled task is alive, and a live transition stops before the flip. A lost
Cordis host deactivates the domain at once. Backend shutdown sets a closing
flag before any wait (nothing reactivates and post-stop ticks persist nothing;
API launches are refused), cancels an in-flight live transition and waits at
most 10 s per domain, and cancels no attempt (restart recovery owns the
leases, as before). Restart is a fresh activation at the row's current epoch after
stale-lease recovery; the missed-fire policy is unchanged (in-memory jobstore,
interval jobs resume at their next interval, cron jobs within their grace,
governed schedules reserve at most one latest due slot), so a cutover equals a
restart for timer phase.

Live operator transitions of these two domains through
`POST /api/runtime/composition/domains/{domain}/owner` return `202` and run as
one background step: drain at E while the row is still `ready`, then the
fenced `transition_domain` writer (`ready → draining → blocked@E+1 → ready` in
one transaction), then reactivation at E+1. Only one transition per domain runs
at a time, and the domain stays claimed (status `transition: reactivating`)
until that reactivation settles, so a released domain already shows its new
activation or its block reason. Only the transition's own task, in its
`reactivating` phase, may activate a claimed domain; no caller can assert that
claim. A failure leaves the domain visibly blocked with its fix, or, when
the row never moved, reactivates it at E without a "recovered" entry; the
status shows `last_transition` (`succeeded` or `failed` with its reason). If
the closing reactivation itself fails (a database or audit error, or a
cancellation outside shutdown), the domain shows `blocked` with
`<domain>_reactivation_failed` at the new epoch and the next tick re-reads the
row at once. A transition is finished when the domain status has no
`transition` field, not when `last_transition.status` is `succeeded`: the
latter is set before the closing reactivation runs.

Visibility: `/api/runtime/status` gains `scheduler_runtime` and
`dispatch_runtime` (`state`, `reason`, `recovery`, the row's `owner`,
`owner_epoch` and `owner_state`, in-flight and live-worker counts, and the
scheduler's `blocked_jobs`). Settings → Diagnostics → Runtime host lists both domains
(state, owner and epoch, the fix, the last transition and the blocked jobs),
and the cockpit's runtime-owner banner shows a domain that is not active (a
disabled scheduler is not shown). Entering `blocked` raises one notification
and one Activity entry per domain; repeated blocked ticks only update the
job's persisted status, and the first activation after a block writes one
`recovered` Activity entry.

Status record (D2): per-job and per-domain status lives in the
`background_job_status` table (`src/scheduler/job_status.py`): `job_id`,
`state` (`ok`, `skipped`, `blocked`, `disabled`), `reason_code`, `recovery`,
`source` (lifecycle, guardian or inference), `since`, `last_attempt_at`,
`last_success_at`, `epoch` and `notified_for`. It holds status, never work.
Each write is one `BEGIN IMMEDIATE` read-decide-write and a monotonic-epoch
upsert (a stale tick never overwrites or clears a newer epoch's status); it
has no ready fence, because a block must be writable while the owner is not
ready. The one notification of a transition into `blocked` is claimed in the
same transaction (`notified_for` = that block's `since`) and delivered after
commit: at most once per transition, also across a restart (a crash between
claim and delivery loses that notification; the persisted block stays
visible). A repeated identical skip (a job polled every second) is a
lock-free read with no write until its audit is due, so its
`last_attempt_at` advances with each audited skip. The background-inference toggles, guardian blocks (#1020), lifecycle
blocks, missed fires (`EVENT_JOB_MISSED`) and the `disabled` scheduler all use
it. The #1020 JSON status file (`background-inference-status.json`) is folded
into the table once per workspace on first use and removed; an unreadable or
invalid file is left in place and not imported. Settings →
Automation → Background jobs reads it; a lifecycle block is cleared only
by that job's next tick under an active domain.

Proof limits: verified with temporary SQLite state and, for the Cordis owner,
host loss and live transitions, the real reviewed child; external transport
and inference denied. Lifecycle mechanics (classification, retention
exemption, disabled scheduler, restart at the current epoch, drain bound and
cleanup through `cancel_job_tree`, unknown drains never flipping, crash after
the flip, boot order without the proof, shutdown) are in
`backend/tests/test_scheduler_lifecycle_1025.py` and
`test_cordis_cutover.py`; the status table, step fences and races are in
`test_scheduler_dispatch_races_1025.py`. A controlled clock drives dispatch
ticks that claim in priority order, hold a scheduled task until its time and
board capacity until a running task settles, and never skip it. With
capacity held by a GoalSnapshot run that the real dispatcher pass admitted,
an operator cancel through the task action route (`cancel_task`) stops the
in-flight tick and cancels the durable tree, and the next tick claims the
waiting tasks in priority order (#1348). Operator cancellation is the
unchanged dispatcher path, reused by the drain. Races are tested on a real governed occurrence (two
ticks reserve one occurrence; one claim wins; a stale epoch reserves none), a
real WorkBoard claim (two dispatch ticks create one attempt; a stale epoch
claims none and leaves the task Ready) and a real dispatch cutover with a task
awaiting approval (the cutover completes, the task stays visibly blocked, and
once answered it is claimed under the new epoch). Not done: an older binary
still rejects an inventory that contains `seraph.dispatch.v1`, so going back
to an older build needs the pre-upgrade backup; the notification is not
written in the same transaction as the native outbox row (it is claimed in
the status transaction and delivered once after commit); the step guard sees
only writes whose SQL starts with `INSERT`/`UPDATE`/`DELETE`/`REPLACE`/`BEGIN
IMMEDIATE`; the real-child cutover tests skip where the reviewed Cordis
package is not built.

### Cordis guardian research (#1008)

[#1008](https://github.com/seraph-quest/seraph/issues/1008) runs the C2.2
goal-research pipeline through three composed Cordis roles in the reviewed
profile: the research service (`seraph.research.v1`), the planning provider
`seraph.goal-plan.v1` (`runtime/cordis/src/providers/goal-plan.ts`) and the
guardian consumer `seraph.guardian-research.v1`
(`runtime/cordis/src/plugins/research/guardian.ts`). `seraph.source-extraction.v1`
selects a format provider per media type from its closed profile config:
`plain-text` and `html-text` (a port of `normalize_source_text`, including the
WHATWG entity table, with a parity test) and `rss-atom`, a hand-written bounded
reader (256 KiB input, depth 32, 4,096 elements, 64 items) that rejects
DOCTYPE/ENTITY declarations, non-predefined entities and non-UTF-8
declarations; feed links stay inert text. A text field longer than 4 KiB is cut
on a code point boundary and ends with `…` instead of rejecting the feed; an
over-long link is dropped rather than cut, so no altered URL is emitted. Script
and style bodies inside Atom xhtml are not content. One UTF-8
byte order mark may precede the declaration. Atom `type="xhtml"` content keeps
its text in document order with breaks at block elements; `type="text"` stays
literal and `type="html"` and RSS descriptions are normalized as HTML. Feeds
served as `application/xml` or `text/xml` use the same reader. An absent planner, consumer, source
extraction plugin or format mapping returns a typed block
(`research_plan_provider_unavailable`, `research_consumer_unavailable`,
`source_extraction_provider_unavailable`, `source_format_provider_unavailable`);
there is no Python planning or extraction fallback. Changing the profile config
is the only way to replace a provider; consumer code is unchanged.

Admission stages a bounded planning request (identities, revisions, public
brief reference/digest, route epoch, strategy binding, issue time, original
deadline and the limit/output ceilings) and admits one goal-less
`goal_discovery_planning_v1` service job per occurrence. The discovery history
lists only the current UTC day's planning jobs for that Goal's programmes, found
by their derived occurrence IDs rather than by scanning every planning row. A plan
from an earlier day that did not succeed is not shown: planning only stages an
inert plan (no contact, inference, cost or external effect), it is never re-run,
and it admitted no discovery job, so it has no `runs` row either. Its recovery is
the current research runtime state and a new occurrence on the next eligible day. Its single
`research.buildPlan` invocation may only read that request and stage one plan;
Python checks every binding field against the request, every limit and output
cap against the ceiling, then `validate_goal_research_plan`, and writes its own
canonical bytes as the plan artifact before the existing discovery admission.
A planning job that did not succeed is never re-run for that occurrence
(`programme_planning_requires_recovery`). Both jobs bind the reviewed package
and profile digests (and so every provider implementation and its config);
a later replacement only affects new admissions and an older job fails with
`stale_output` before any inference or contact.

Python keeps pinned HTTPS, site policy/SSRF checks, consent and readback
receipts. Each fetched public source is adopted as a bounded `raw_source`
artifact (media type and UTF-8 body only, no URL, path or credential), then one
`research.executeAccepted` call lets the consumer read the adopted extraction
request and raw sources, extract them, stage each normalized snapshot and read
it back. A snapshot is adopted through the existing discovery artifact owner
only when it binds the raw digest and the job's pinned source provider and
config digests. For the `plain-text` and `html-text` providers Python also
recomputes `normalize_source_text` over the staged bytes (before taking the
job writer) and rejects a differing output for that slot only
(`source_output_mismatch`); the HTML provider matches Python's `re.I` tag-name
case folding (`ı`/`İ`/`ſ`) with explicit character classes, and a script/style
closing tag accepts exactly the characters whose CPython simple lowercase equals
the opening tag's (`i`/`I`/`İ` together; `ı` and `ſ` only themselves); `rss-atom` output is provider-attested (Python
bounds it but has no reference feed parser). Both normalizers strip comments,
script/style blocks and tags with linear scans, so unclosed constructs cannot
stall the shared child. Feed, size and line-ending rejections are recorded per
source slot and appear as unavailable coverage. A rejection the consumer claims
is recorded with a Python-checked reason: for `plain-text`/`html-text` slots
Python's reference normalizer decides (a slot it would have extracted is
recorded as `source_output_mismatch`), and a feed slot may claim only what the
`rss-atom` provider can report; the slot stays rejected either way. Each slot is
decided once: the snapshot adoption and the rejection checkpoint each check the
other inside their own job writer transaction and revision compare-and-set, so a
rejection that lands first denies the adoption (`native_research_replay_denied`)
and a checkpoint whose inputs predate an adoption is refused (#1083). If the
host flips between planning and discovery admission and the sealed plan's
deadline passes first, the occurrence is recorded once as failed
(`deadline_expired`); it was never claimed, contacted or charged, so it does not
hold the next day's occurrence. Block reasons shown to the
operator come from a fixed Python allowlist; any other child reason is recorded
as `research_provider_blocked`. The canonical `DiscoveryBriefV1`, Inbox digest and Work
Board projection are unchanged, the first run still returns findings, and every
result records `no_learning`. **Inspect discovery runs** adds `research_runtime`
(live role readiness and recovery), `planning` jobs and per-run
`research_blocked_reason`, each with its recovery text.

Discovery therefore requires the Cordis host. The backend lifespan starts it
with `CORDIS_NODE_PATH` when set, otherwise the `node` on PATH (Node 22.12+ or
24.x). `./manage.sh -e dev local up|run` first runs a keyless preflight with the
same Node: when the package is missing or stale it runs `cordis build`; like the
frontend it never installs dependencies, so a fresh checkout first runs
`npm ci --prefix runtime/cordis --ignore-scripts`. Otherwise it prints the
blocked reason (`build_dependencies_missing`, `node_unsupported`, ...) and the
exact fix, and starts the backend [management-only](#management-only-start-1210). The host's `node --version` probe
runs as an asyncio child, so the backend keeps serving while it runs, and
shutdown kills and reaps it. It has no short limit, so a slow first run (macOS
checking a new Node binary) never reads as unsupported; only a probe still
running after 120 s is killed and reported as `node_probe_unresponsive`, and
the next start probes again (#1424). Runtime status (Settings → Diagnostics →
Runtime host)
and the discovery panel carry the same fix (`recovery`): install Node 22.12+/24
and set `CORDIS_NODE_PATH`, run the `npm ci` above, or run
`./manage.sh -e dev cordis build`, then restart. The backend container image
builds `runtime/cordis` in a `node:24.13.1-bookworm-slim` stage pinned by its
image digest (Compose `additional_contexts`, which needs Docker Compose 2.17 or
newer, npm 11.8.0, `npm ci --ignore-scripts`, `npm run build`) and copies that
Node binary and the built package to `/runtime/cordis`, the path the backend
resolves.

Raw public sources up to the plan's `max_source_bytes` (256 KiB) cross to Cordis
as one staged envelope read in bounded 64 KiB `artifacts.read` chunks at UTF-8
aligned offsets, ending with an empty chunk; the digest covers the whole
artifact and the frame limit is unchanged. Normalized snapshots stay capped at
64 KiB. The guardian research invocation may make up to 64 callbacks (other
invocations keep 16). Real-child acceptance tests deny Python sockets/DNS and
use fixed in-memory transports; CI builds the package with Node 24.13.1 (npm
11.8.0) and sets `SERAPH_CORDIS_TEST_NODE`, and the suites skip elsewhere
without it.

### Bounded general document reading

**Status:** Partial; availability follows the independently reviewed installed
revision containing the milestone. [ADR-031](./decisions/031-bounded-general-documents.md) owns the
separate `document.read.v1` target; invoice comparison above remains unchanged.

The finite local profile selects one PDF, DOCX, XLSX or UTF-8 CSV against a
current bounded Goal. Reserve its exact byte length/digest, stream the original
to the authenticated document-source endpoint, seal its encrypted readback, then
request one explicit bounded selection. The private response includes physical
PDF page, DOCX paragraph/table or spreadsheet cell references and the immutable
original digest. Spreadsheet formula literals and cached values remain separate;
cached freshness is unknown and nothing evaluates a formula or macro.
Array-formula anchors retain the exact literal text and their inert cached value;
data-table formulas or formula objects without expression text explicitly block
the selected extraction, with no object representation returned as evidence.
Scanned, protected, malformed, external-link and oversized sources show unsupported state
and recovery instead of invented content. Private evidence never enters generic
task events, and selection grants no source/model egress or learning authority.

After a successful private read, select at most 16 individual cited paragraphs,
pages or table cells and acknowledge their local use. “Propose local preparation”
persists an inert one-step Work task; review and accept it in its existing Work
card. This path makes no model call and grants no model egress. After execution,
explicitly open the authenticated private preparation from that same card,
including after reload. It presents only the exact selected literal excerpts
with citations and separate inert formula/cached-value fields; cached freshness
remains unknown. The complete private view is capped at 16 KiB and is never
truncated. Missing or changed source/Goal/Root, incomplete native execution or
unverified readback blocks that view. Ordinary artifacts contain references and
digests, never these excerpts. Response loss offers an explicit retry of the
same proposal key; selection changes clear it and do not automatically create,
accept or execute another task.

The source index preserves redacted owned reservations after reload. Explicit
deletion requires the current revision, tombstones first and frees charged quota
only after exact private cleanup. It shows whether this host's actual bounded
cross-process upload-lock proof is ready; an unproved, stopped or changed
filesystem profile blocks new uploads with a readable recovery state. Restart
the managed document service to obtain a fresh local proof. That runtime check
applies on each peer host; this receipt does not establish native macOS execution.
Reading needs the same hard parser memory limit as comparison. On macOS, which
cannot set it, a read returns `blocked` with reason
`document_memory_limit_unsupported` and a plain `message` ("Seraph can't read
documents on this computer. It needs a memory limit that this operating system
can't set. This works on Linux."); the cockpit shows that text instead of asking
for a replacement file. Document reading runs on Linux
([#1350](https://github.com/seraph-quest/seraph/issues/1350)).
Interrupted uploads show their upload writer kind and a separate cleanup-only
reconcile control. Recovery must exclusively acquire the original generation/
slot/nonce/source/owner-bound private lease inode before releasing the writer;
it never retries, seals or adopts partial bytes. A held, missing or replaced
lease remains charged. Unknown parser cleanup holds the host slot
across new requests and restarts. Original-reader reconciliation accepts only its
private nonce/job/digest/generation/PID-bound positive wait witness; a reap
without recorded output does not reconstruct evidence. The same source family
reuses current canonical input-artifact ownership, encryption and quota owners;
there is no second store or queue. Independent original deadlines and positive
supervision bound two lifetime attempts. Local extraction makes no provider call.
Parser prelaunch filesystem failure does not publish a host slot. After positive
reap, evidence adoption rechecks current Root and exact active Goal revision in
the same canonical writer; stale authority releases positively closed parser
capacity but adopts no evidence. A cancelled or unadopted encrypted candidate
can remain cleanup-required until exact private deletion, with quota retained.

Linux local format/process receipts establish only their checked mechanics.
macOS has a named native network-denial adapter but no native execution receipt;
unavailable resource or network confinement visibly blocks this optional profile
while the CPU core stays usable. This profile establishes literal extraction,
not OCR, malware certification, model understanding or general usefulness.

### Explicit local document builds

**Status:** Planned target with #1011 feature-branch implementation; installation
and independent full-journey review determine availability. The generation
subsection of [ADR-031](./decisions/031-bounded-general-documents.md#explicit-operator-authored-generation)
owns this contract separately from literal source extraction.

In Work → **New task** → **Describe a task**, select **Build a local editable document and PDF**.
The editor authors report, brief or workbook fields and
validates their finite specification. Optional citations choose exact adopted
source leaves; private discovery and selection reuse the original evidence.
Create a private immutable build, review its signed specification/source/limits,
prepare its inert one-step task, then reload the task-bound review and explicitly
accept it through Work. Edits require a fresh immutable build and review. This
path does not compose with a model or automatically repair content. The retained
private-build list restores the original charged build and Task after reload;
discarding an unbound staged build requires an explicit retirement request.

One original C1 native child renders editable DOCX/XLSX and direct PDF from the
same validated specification. Its encrypted private build reserves 24 MiB in
addition to any source charge. Genuine queued comparisons/builds share priority
ordering and the source/comparison/build families share durable process capacity;
Unknown or unreaped writers block new launch. A denied build retains its original
queued child without claim/contact. Workbook literal strings remain strings;
only separately declared supported formulas are calculated in the generated file.
Imported formulas remain inert evidence.

Outputs appear on the same Work task only after original native success, positive
original supervisor closure and current-owner physical readback. The original
invocation must positively close stdin, consume complete bounded stdout EOF and
wait on its supervisor before issuing its private persisted supervision proof.
A parser witness alone or missing outer receipt after restart retains Unknown
and capacity; cleanup cannot reconstruct a callback from status or PID absence.
Physical capacity release does not settle Task, effect or cost state.
Authenticated downloads use fixed MIME
types and server basenames, with no-store/nosniff responses. Missing PDF retains
the verified editable output and a bounded warning. Output publication reserves
exact pending inventory before filesystem work and verifies actual private bytes
outside the final native writer. That writer consumes the source-issued private
readback proof and exact current authority/revision bindings without opening or
decrypting output files. A missing or changed proof retains the charge. Readback
and SQL are not filesystem-atomic: same-user replacement after the read remains
a local race, so later downloads and retirement revalidate physical bytes.

**Retire generated files** preserves separate retirement predicates. Successful
or degraded output requires the original terminal Task, positive supervision and
verified physical output. Outputless retirement instead requires the protected
`fully_cancelled` stop: blocked Task with native-cancel reason, ended cancelled
Attempt, cancelled parent and complete settled original child/effect/cost set,
with no adopted output. A never-launched build still needs that same protected
full stop before Goal deletion or the original cutoff; zero contact alone is
insufficient. Later current authenticated cleanup under Goal drift or expiry can
only reduce retained capacity. It grants no preview, download, renewed execution
or automatic replay.

Retirement tombstones reads before checking the exact fixed encrypted and pending
fragments, unlinking and fsyncing, then returns quota only after the unchanged
original owner/revision CAS. Missing/foreign files, partial unlink and Unknown
closure keep the charge and show recovery. The original source and Task audit
remain retained. One cleanup reconciliation reread is bounded to 4 KiB inside
its writer; a stalled filesystem can still stall that writer. Build metadata
reserves finite supervision headroom before launch (1,781-byte private codec
inside the 8,192-byte metadata ceiling). The shared historical inventory blocks
at its 4,096-row ceiling without eviction or a recovery bypass. The sequential
journey reaching a 4,097th historical row remains unexecuted; finite overflow
checks are not that proof.
Actual CPU/Linux receipts do not establish native macOS execution.

> **OpenRouter inference contract:** the integrated #736/#775 foundation
> routes ordinary text, vision, and embedding work through the governed OpenRouter path
> and removes the GPU/model-server/VLM wrapper prerequisite. The historical GPU
> topology below remains documented as pre-#775 `develop` evidence and rollback
> diagnostics, not a startup dependency. Named missing platform/provider receipts
> remain unverified; integration does not establish them.
> Accepted target: [ADR-035](./decisions/035-near-tee-hosted-inference-only.md) (Planned).
> [ADR-025](./decisions/025-near-https-text-inference.md) permits only the separate
> optional NEAR HTTPS text capability described above.

> **OpenRouter retired (ADR-035, #1147 PR3a):** OpenRouter is retired by policy.
> No route makes new OpenRouter contact: chat, agent and guardian turns, reports,
> Cordis `inference.request`, screenshot vision, embeddings, capability checks
> and screen-analysis provider selection all fail closed with the stable reason
> `openrouter_retired`, with no fallback. Text routes, including streaming
> chat, chat-agent tool turns and Cordis `inference.request`, run on the NEAR
> TEE text slot and screenshot vision on the NEAR TEE vision slot once the
> operator configures them (see below); routes without a ready slot, and
> embedding routes (PR3d, evidence-gated), report **blocked**
> (`no_active_provider` or the slot reason) in
> `/api/runtime/status` and Settings; this is expected and not a crash. The optional NEAR text Work
> capability (ADR-025) is unchanged. Retained OpenRouter configuration,
> credential, receipts, ledger rows and Unknown liabilities stay readable and
> settleable through Inference accounting. Work verticals move to the NEAR
> TEE text slot (#1159, **Partial**): general-task and specialist planning,
> Work Board card proposals, guardian opportunity assessment and plans,
> research dossiers, Mail reply drafts, Calendar meeting prep,
> communication preparation and repository repair (#1184) run there,
> settling from NEAR billing with no fallback. Repository repair's
> code-egress review shows the exact NEAR request body and names NEAR
> (`near_tee.text via near_tee`): the NEAR gateway receives the selected
> source and diagnostics as plaintext, attestation is not verified by
> Seraph, and only that consented body can be sent.
> Without a ready slot each vertical blocks with its stable reason, which the
> Work Board explains. The OpenRouter sections below
> describe the retained configuration and historical mechanics, not a live route.
> Chat reports the block as `route_reason: openrouter_retired`; Cordis
> `inference.request` reports the same precedence as the verticals
> (`provider_policy_revoked` when model egress is revoked, then the slot's own
> reason, else `openrouter_retired`/`no_active_provider`). Without a NEAR TEE vision
> slot, screen analysis reports no cloud provider (`provider: ""`,
> `provider_blocked_reason: openrouter_retired`); with one it reports
> `provider: near_tee` once the operator chooses it (#1147 PR4). It always refuses `openrouter`; the next screen-analysis settings save rewrites a
> stored `openrouter` provider and model to empty.

This is the short operator-facing description of the current application. For
the target product and locked decisions, read the
[Project Constitution](./00-project-constitution.md). For exhaustive shipped
detail, read [Development Status](./STATUS.md).

## Governed OpenRouter topology

```text
Seraph frontend       http://127.0.0.1:3001
  -> Seraph backend   http://127.0.0.1:8004
  -> OpenRouter       https://openrouter.ai/api/v1
```

The backend and canonical workspace remain local on a CPU-capable host.
[ADR-008](./decisions/008-portable-core-and-consented-context.md) defines macOS
and Linux as peer core-host targets. This accepted target does not establish
new platform-specific capture or execution readiness; each selected optional
adapter/profile must report its actual proof and availability. Ordinary
text, vision, and embedding inference is admitted through the governed
OpenRouter profile. A missing key, empty upstream allow-list, missing cloud
consent, or unverified capability blocks the request and is
reported as configuration-required or degraded. The env-driven local model
path and the VLM wrapper are retired (ADR-040): their `LOCAL_*`,
`SERAPH_VLM_*` and `LOCAL_VLM_*` variables are ignored, and startup logs a
notice naming any that is still set. "Your own server" in Settings → Model is
the only path to an operator-run model.

The keyless implementation and health paths do not call OpenRouter or any local
GPU/VLM service. Deterministic tests, intercepted transport tests, static
configuration checks, and negative boundary checks are sufficient for the Epic
merge gate. Live provider quality, embedding, edge, voice, and Telegram
receipts are optional operator evidence and remain explicitly unverified until
a separately authorised canary supplies them.

The production compose path keeps the backend on a private Docker network and
does not publish its API port. The managed direct local stack is a development
HTTP surface only; do not run `./manage.sh -e prod local up` or use it as a
production browser path because the production auth cookie is secure and
requires HTTPS. The recommended production install is the native host
(`./manage.sh -e prod host build`, then `./manage.sh -e prod host up`). The
private compose path also works, without agent commands:

```bash
python3 backend/production_preflight.py --env-file .env.prod --format json
./manage.sh -e prod identity
./manage.sh -e prod up -d
```

Expose the authenticated API and browser through a deployment-specific HTTPS
ingress. This slice does not provide that ingress or claim a live host
acceptance receipt; those deployment and identity edges remain separate work.

The CPU-host preflight reports core/auth/workspace readiness separately from
OpenRouter configuration. It performs no provider request and does not inspect
CUDA, model weights, a local model server, or the VLM wrapper. Missing
OpenRouter credentials or policy are visible as `configuration_required`; no
local fallback is selected. When run on the host, its
`canonical_workspace_mount` check is explicitly `deferred`: only the backend
container can read `/proc/self/mountinfo`. Compose sets the mount-check flag,
and the container preflight fails closed before startup when the bind evidence
is missing.

### Shared inference lane (ADR-035, ADR-037)

The shared lane bounds (max queued, one in-flight request, per-owner
outstanding, retries) belong to a provider-neutral `inference_lane` object.
They are queue and concurrency bounds, not cost limits, and have safe
defaults: a settings file with no `inference_lane` section uses them. Since
#1284 ([ADR-037](./decisions/037-no-local-cost-limits.md)) the lane has no
spend ceiling and no reserve review, and there is no **Shared inference lane**
panel. An older settings file that still carries
`spend_ceiling_microusd` or `request_reserve_review_microusd` loads unchanged
(its configuration digest and consent stay current); the fields are ignored and
dropped on the next ordinary save. A `PUT /api/settings/model-fabric` that
sends them, or any `request_cost_bound_microusd` or `max_cost_microusd`, is
accepted and the fields are dropped; they are never echoed back. Spending
limits are set in the NEAR account. Independently of any save, startup publishes the same route-scoped
revoke once (witnessed, revision CAS, no ledger change, idempotent); a failure
is shown as `route_revoke: degraded` under Settings and never stops startup.

### Settings tabs (#1280)

Settings has six tabs and always opens on **Model**. #1280 is complete: every
tab now follows the card rule (a plain status, at most one button, the rest
under a closed **Details**), or, on Diagnostics, closed folds. A merged tab adds
a heading naming the old tab only where the panel doesn't already show that
name; the old **Policies** group is now called **Permissions**.

| Tab | Holds (old tab) |
| --- | --- |
| **Model** | Model card, **Where models run** (NEAR AI or your own server for text, screenshots and memory search), then one-line **Screenshot analysis** and **Memory search** rows (Model) |
| **General** | Theme, workspace hints, interruption mode, and the operator session under a closed **Session details** (General); **Permissions**: tool policy, MCP access and approval mode (old Policies) |
| **Accounts** | One card each for Telegram, Calendar, Mail, GitHub, Forgejo, Moltbook and Desktop (old Native) |
| **Automation** | One card each for Workflows, Goal watches (old Guardian), Repo sandbox, Agent network, Screenshot folder, Background jobs and Reports (end-of-day reports and email delivery) |
| **Extensions** | One card each for Skills, Find more (old Discover) and MCP servers |
| **Diagnostics** | Closed folds: Runtime host, Model routes, NEAR slots, NEAR text (legacy), Cost ledger, Capability checks, Audit log |

On **General**, theme, workspace hints and interruption mode stay on top. The
operator session (who is signed in, when the session ends, **Refresh** and
**Sign out**) sits under a closed **Session details** that only you open; a
deep link to General doesn't unfold it. In a local no-login session it shows
the no-login badge and no buttons. **Permissions** holds three switches, each
option with one plain line:

| Switch | Options |
| --- | --- |
| Tool Policy | Safe: read-focused tools only · Balanced: allow edits, block high-risk tools · Full: all tools, including shell commands and the vault |
| MCP Access | Disabled: hide external MCP tools completely · Ask First: allow MCP tools, but approve every call · Full: allow MCP tools; High-Risk Approval decides when to ask |
| High-Risk Approval | High Risk: approve shell, secret and MCP actions · Off: run risky tools without confirmation |

The Settings window keeps one height on every tab (at most 820px, or the
screen height less the margin on a short screen), so switching tabs doesn't
resize it; the content scrolls inside under the sticky tab bar, whose labels
are 12px. Under 640px wide the tabs stay one row that scrolls sideways, and
the active tab is scrolled into view in that row. The footer shows the release version from
`frontend/src/config/release.ts` (for example "Seraph v2026.12.2"), not a fixed
number.

Each Accounts card (#1280 PR 4, `AccountCard` in
`frontend/src/components/settings/settingsLayout.tsx`) shows the service name,
one plain status line and at most one button; everything else sits under a
closed **Details**, which holds the panel's earlier controls unchanged. The
status comes from the same read the controls use, and the first state that
applies wins:

| Card | States, in order (button in bold) |
| --- | --- |
| Telegram | Checking · can't read (**Try again**) · Not paired (**Pair Telegram**) · Paired, notices need your OK (**Allow notices**, which opens Details on **Grant transit consent**) · Paired and allowed, but delivery not live yet · Paired, notices on (only when live delivery exists). While paired, a problem Telegram reported turns the card amber |
| Calendar | Setup not confirmed (**Review setup**) · can't read (**Try again**) · Checking · Connected: label · needs attention, with the stuck state in words (**Review**) · Sign in to connect (no button) · Not connected (**Connect calendar**). When a later read fails, a connected card turns amber and says it shows the last state seen |
| Mail | The same states for Gmail, with **Connect Gmail**, including the sign-in and last-state-seen lines |
| GitHub | Checking · can't read (**Try again**) · Needs your OK, no repository chosen (**Choose repository**) · Needs a credential (**Choose credential**) · Allowed for owner/repository · Needs your OK for owner/repository, or again after a new login (**Give your OK**) |
| Forgejo | Sign in first · can't read (**Try again**, which redoes the whole first read; it comes first even when a request isn't confirmed, since the retry under Details needs that read) · request not confirmed (**Review**) · Checking · Off, optional (**Set up**) · disconnected, set it up again (**Set up**) · Set up, but Forgejo isn't available to verify the account (**Review**) · Set up, account not verified (**Verify account**, which opens on the reading OK, or on the Goal the session job needs once reading is allowed) · signed in, reading needs your OK (**Give your OK**) · signed in, but the site is unavailable (**Review**) · Connected as login |
| Moltbook | Sign in first · can't read (**Try again**, which redoes the whole first read; it comes first even when a request isn't confirmed, and stays until that whole read succeeds) · request not confirmed (**Review**) · Checking · Off, optional (**Set up**) · Off after being turned off (**Set up**) · Set up, account not checked yet (amber; every new import starts here) · Set up as account, not claimed yet (amber) · Set up as account |
| Desktop | Checking · can't read · live (**Send test notification**; the copy under Details shows only while the link is down) · turned off · needs a permission · running, waiting for a window · not running. The second line counts waiting desktop notifications, and says when a later read failed and the line is the last state seen (that wins over a test result). When the app is off on purpose it points to how to turn it on |

A button whose only job is to open Details (Pair Telegram, Connect calendar,
Connect Gmail, Choose repository, Give your OK, Set up, Verify account, Review)
opens it on the first field to fill in, or on the control to check, and then
steps aside. No card button saves anything or gives consent: consent is given
only under Details, next to its explanation. **Try again** re-reads, and
**Send test notification** is the panel's existing test. A save still in flight
is not shown as unconfirmed. When a later read or action fails, GitHub, Forgejo and Moltbook keep
their last line but turn amber and say it may be out of date. Calendar reschedule profiles sit under the Calendar card's
Details, GitHub activity under GitHub's, and selected-text pairing under
Desktop's. If the field to focus is disabled, focus stays on the card's
Details control. Button words several cards share carry the card's name for
screen readers ("Set up Forgejo", "Try again for Telegram", "Review Calendar").
A card says Checking until its first read answers; Moltbook's Details refresh
and retry wait for that read. After a desktop test notification the card shows
the result beside the current waiting count. A Settings deep link to an
Accounts card (for example the "Needs you" rail's **Open Settings → Accounts →
Desktop**) opens that card's Details.

The Automation tab uses the same card (#1280, design section 3). Each card's
line comes from a pure function over the panel's own reads (`workflowsCard`,
`goalWatchesCard`, `repoSandboxCard`, `agentNetworkCard`,
`screenshotFolderCard`, `backgroundJobsCard`, `reportsCard`), and the first
state that applies wins:

| Card | On top | States, in order (button in bold) | Under Details |
| --- | --- | --- | --- |
| Workflows | Each workflow's name, one-line description and on/off switch | Checking · can't read (**Try again**) · No workflows yet · N workflows can't run right now (**Review**, which lands on the first one's entry) · all off · N of M on, or all on | Step count, risk, approval, tools and skills, what is missing, the draft button, Reload |
| Goal watches | Each watch's goal, what it watches (only the host for a web address), and its next run (worked out from its schedule in its own time zone), or paused, runs only when you start it, or blocked | Checking · can't read your goals or the watches (**Try again**, which reads both) · No goals to watch yet · No goal watches yet (**New watch**) · the watch is blocked, or N of M are blocked (**Review**, which selects the blocked watch's goal and lands on that watch) · N goal watches (**New watch**) | The goal picker and new-watch form, legacy 15-minute schedules, each watch's record and its run, approve, cancel, recover and correction buttons, Refresh watches, Refresh goal labels |
| Repo sandbox | Status only | Checking · can't read (**Try again**) · Off · Ready (Docker), or Ready with each job asking for your OK (local runner) · Blocked: not verified yet (**Check sandbox**, which reads the status again) | Backend and profile selectors, the boundary and posture text, save selectors, refresh status |
| Agent network | Status only | Checking · can't read (**Try again**) · the saved list can't be read, so nothing is allowed (**Review**, on the add field) · Nothing allowed (the default) · N allowed but not in effect, or some not in effect (**Review**, on the reason) · N local services allowed | The list with Remove, the add form, the approvals note, always-refused ports |
| Screenshot folder | Status, and the folder path as the second line | Checking · can't read (**Try again**) · can't read the folder details (**Try again**) · No folder chosen, or Seraph can't read this folder (**Choose folder**, which lands on the folder picker; none while the path is locked by the environment) · Automatic scanning is off · On, with image and waiting counts | Folder field, Choose and Save, analysis switch, provider, the counter rows, inspect address, Scan folder, Clear stale |
| Background jobs | One on/off switch per job | Checking · can't read (**Try again**) · saved choices can't be read, so every job is paused (**Review**, on the confirm tick) · the scheduler is off · No background jobs · N jobs are blocked (**Review**, on the block reason) · all off · N of M on, or all on | Call estimates, last run and skip, block reasons and fixes, the replace-unreadable confirmation, what the switches don't cover |
| Reports | Status, and where reports go (kept in Seraph, also emailed, or email not fully set up) | Checking · can't read (**Try again**) · Off · On, but the report folder can't be written · On, every day at HH:00 (no button) | Report folder, provider, hour, receipts, Preview, Send and Test, email delivery rows |

A switch on top saves exactly as it did before; a card button never saves,
runs, toggles or gives consent. Choosing a folder, adding a watch and
replacing unreadable job choices all stay under Details. When a read fails
after an earlier one succeeded, an Automation card keeps its last line, turns
amber, says it shows the last state seen and offers **Try again**; Screenshot
folder and Reports do the same when a later read reaches only the
screen-analysis fallback; while Seraph can't read the folder settings, the
screenshot folder's Choose and Save wait and say why. When a switch, save or report action fails, a card
turns amber and says it may be out of date; an Agent network entry the server
refuses is not such a failure, since nothing changed, so it neither sets nor
clears that mark: only a save that goes through, or a fresh read of the list
(**Refresh list** under Details after a save with no clear answer, or
**Try again**), clears it. Workflow on/off
switches and the draft button are named like the Extensions ones below. A Settings deep link to an Automation card (for example
`openSettingsSection("guardian")`) opens its Details.

The Extensions tab uses the same card (#1280, design section 3), from
`frontend/src/components/settings/ExtensionsCards.tsx`. Each card's line comes
from a pure function over the tab's own reads (`skillsCard`, `findMoreCard`,
`mcpCard`), and the first state that applies wins:

| Card | On top | States, in order (button in bold) | Under Details |
| --- | --- | --- | --- |
| Skills | Each skill's name, one-line description and on/off switch | Checking · can't read (**Try again**) · No skills yet · N skills, all off · N skills, M on (no button) | Each skill's "needs:" tool list, Reload skills |
| Find more | Each catalog entry's name, description and its own **install** (or **update**) button | Checking · can't read (**Try again**) · Nothing to add right now · one or more can't be installed (**Review**, which lands on the first one's entry) · N extensions, M installed, and how many have an update (no button) | Each entry's kind, "needs:" tool list, what a pack adds, why one can't be installed, the last install failure |
| MCP servers | Each server's name, status dot, description and tool count, and on/off switch | Checking · can't read (**Try again**) · No MCP servers yet (**Add server**) · N servers need a token (**Set up**, which lands on the first one's token button) · N servers can't connect (**Review**, on that server's reason) · all off (**Add server**) · N servers, M connected (**Add server**) | Each server's address and error, its token, test and remove buttons, the token form, the new-server form and its **Save server** button |

**Add server** on the card only opens Details on the new-server form's name
field; **Save server** in the form is what adds the server. Install stays a
per-row button, and the on/off switches save exactly as before. When a read
fails after an earlier one succeeded, an Extensions card keeps its last line,
turns amber and offers **Try again**; when a switch, reload, install, add or
remove fails, it turns amber and says it may be out of date, with the reason
under Details until the next such action. A failed MCP test does not mark the
card: its answer shows under Details for a few seconds, and the server's row
and the card's "can't connect" line already say when a server fails. Each
on/off switch is a screen-reader switch named for its item, with its on or off
state read apart ("research, switch, on"), so its name never flips. Every
install, update, test, token, remove and draft button's name starts with the
word it shows, then its item ("install for notes", "test for files", "setup
for files", "key for files", "remove for files", "draft for brief"). The tab mounts only while it is shown, so the skills,
catalog and MCP reads (and the five-second MCP poll) start only then. A deep
link to `skills`, `discover` or `mcp` opens that card's Details.

The service tab is **Accounts**, not "Connections", because the cockpit already
has a Connections page. Every old section id still works as a deep link
(`openSettingsSection` in `frontend/src/lib/settingsNavigation.ts`, and the
WebSocket `settings_section` field): it opens the tab that now holds the panel
and scrolls that panel into view, for example `native` opens Accounts at the Desktop card (old Native) with
its Details open, `policies` opens General at Permissions, `audit` opens Diagnostics, and
`artifacts` and `model` open Model; `background-jobs` opens Automation at
Background jobs. The panel stays in view while panels above it load their
data (a ResizeObserver re-places it, no timer), until the operator scrolls,
types, touches or clicks inside Settings, or focus moves into it by any route
(`focusin`), switches tab or closes Settings. The
tab bar stays visible at the top while Settings scrolls. Only the active tab mounts, so Skills,
Discover and MCP load (and MCP polls) only while Extensions is open.

#1280 PR 3 emptied the Model tab's old "Advanced and diagnostics" fold. Nothing
was removed and every control saves through the same endpoint as before:

| Control (old place: Model → Advanced and diagnostics) | Now | Deep link |
| --- | --- | --- |
| Screenshot folder path, Choose, Save; analysis switch, provider, counters, inspect address, Scan folder, Clear stale (under the folder card's closed **Details**) | Automation → Screenshot folder | `screenshot-folder` |
| End-of-day reports (Preview, Send, Test) and Email delivery | Automation → Reports | `reports` |
| Cordis runtime host (host dump, composition and package hashes, `seraph.*.v1` domain owners) | Diagnostics → Runtime host | `runtime-host` |
| Inference gateway, model-fabric topology, profiles, routes, fallback, proofs | Diagnostics → Model routes | `model-routes` |
| NEAR TEE text, vision and embedding slot editors, catalog receipts, re-index | Diagnostics → NEAR slots | `near-slots` |
| NEAR text (legacy) | Diagnostics → NEAR text (legacy) | `near-text` |
| Spend history / inference accounting | Diagnostics → Cost ledger | `cost-ledger` |
| Manual canaries, Prove route, proof lifetime | Diagnostics → Capability checks | `capability-checks` |
| Audit log (was already on Diagnostics) | Diagnostics → Audit log | `audit` |

Diagnostics folds are closed when the tab opens and mount their content on
first open, so the audit log fetches only once its fold is opened; a deep link
opens the fold it names. The cockpit's "inspect accounting" action opens the
Cost ledger fold.

The **Screenshot analysis** row reads `/api/settings/artifact-storage` (screen
switch and provider) and the NEAR vision slot. It says Off, Paused (needs your
OK), One quick test left, Blocked or On. **Turn on** asks for both the plaintext
OK and the separate screenshot OK (never pre-ticked), saves only the vision
slot with the stored values and no key, sets the analysis switch to the NEAR
vision slot, and runs the free catalog check; it makes no paid call. **Run
test** shows its cost line (four checks) before the click. **Turn off** only
switches analysis off; withdrawing screenshot consent stays in the NEAR slots
fold. The **Memory search** row reads the NEAR embedding slot and index
projection. Since OpenRouter's retirement there is no usable embedding model:
the NEAR embedding slot stays shut on the ADR-035 evidence gate, so the row says
"Off. There is no embedding model to use right now." and that search matches
words, not meaning, with only a **Details** link; it offers nothing to turn on.
There is no Budget row ([ADR-037](./decisions/037-no-local-cost-limits.md)).

### The Model card (#1280)

The **Model** tab (formerly "Models & OpenRouter") starts with the Model card:
one status line saying whether chat works, the model in plain words
("DeepSeek V4.1 Flash, hosted by NEAR"), and at most one button. Below it sit
the Screenshot analysis and Memory search rows. Everything the tab showed before
(Cordis runtime host, screenshot folder, model routes, the retired OpenRouter
setup, NEAR text, the detailed NEAR TEE panel below, accounting and canaries)
moved unchanged to Automation or a closed Diagnostics fold (#1280 PR 3, table
above); the card's **Open Diagnostics** button opens the NEAR slots fold.

The card reads `GET /api/settings/model-fabric` and
`/api/runtime/status.effective_runtime` and shows the first of ten states that
applies: `loading`; `unreadable`, settings unreadable (**Open Diagnostics**,
which opens the fold); `missing_key` (one key field, **Save key**);
`not_set_up` (model picker and consent tick, **Turn on chat**); `needs_ok`
(**Allow and turn on chat**); `near_down`, NEAR not answering (**Try again**);
`needs_test`, one quick test left (**Run test**); `route_unknown`, route status
unreadable (**Try again**); `ready`, chat on (**Change model**); or `blocked`
for another reason (**Open Diagnostics**). First-time order is key, then model
and OK, then test; there is no budget step. Since #1284
([ADR-037](./decisions/037-no-local-cost-limits.md)) the card has no new-month,
overrun, no-budget or budget-used state and asks for no dollar amount. "Chat is
on" needs both `effective_runtime.inference_ready` and a ready text slot with no
reason code, and reads "&lt;Model&gt;, hosted by NEAR. $3.20 used this month."
(with "2 requests are not priced by NEAR yet (all months)." when some are
unpriced, or "Nothing spent this month."). The unpriced count covers every
month, not only this one. Spend history labels an unpriced request "answered,
not priced yet" only when the provider answered; a call that failed after contact reads
"no answer, not priced", one whose outcome restart recovery lost (reason
`provider_outcome_unknown`, also shown for such rows recovered before #1284)
reads "outcome unknown, not priced", and one still running "in progress". "NEAR not answering" is only this session's last
failed required check. The card adds no time logic of its own.

**Allow and turn on chat** is enabled only after the operator ticks "I
understand NEAR sees my messages as plain text: no end-to-end encryption, and
Seraph does not verify NEAR's secure hardware." The tick is never pre-ticked and
resets after every save. The click saves the stored text slot unchanged with the
acknowledgement and no `api_key` (the stored key is kept), runs the free catalog
check at the new revision, then runs only the missing chat checks (`health`,
`latency_ms`, `text`, `streaming`, `tool_use`, then the optional
`structured_output`, whose failure never blocks chat). The cost line ("It
sends 6 tiny paid requests, about $0.02 in total." for example, computed from NEAR's listed
price) is on screen before the click, and the card never runs more paid checks
than it showed. Every step uses the existing endpoints; consent and check
semantics are unchanged. Under the card's own closed **Details** are the slot
limits, catalog receipt, check results, reason codes, the line "Spending limits
are set in your NEAR account.", **Run structured output check** and a **Turn
off chat** link. There is no "Per-request reserve" row.

A blocked chat message is plain and provider-neutral ("Chat is paused until you
give your OK. Nothing was sent.") and never names a cost reason: a chat turn is
blocked only for no OK, revoked egress, no key, no model, a missing test or
capability, a conversation too large for the model, unreadable configuration or
NEAR not answering. The WebSocket error frame carries `code`,
`recovery_action` and `settings_section: "model"`; the chat shows an **Open
Settings** button that opens the Model tab with the card in view.

### Run the text slot on your own server (ADR-040, #1452 PR 2 to PR 4)

Status: **Partial** until live operator use; nothing is enabled by default.
In **Settings → Model → Where models run** (below the Model card):

1. Each slot (text, screenshots, memory search) shows **NEAR AI** or **Your
   own server**. NEAR AI is selected for every slot. Choosing Your own server
   saves nothing by itself. Screenshots and memory search are described in
   the next section.
2. Enter the server address (for example `http://gpu-host:18081/v1`) and, if
   the server wants one, an API key. The key is write-only: afterwards the
   panel shows only "API key saved (fingerprint …)", with **Replace key** and
   **Remove key**. A note says the server must be on this computer, the local
   network or Tailscale, and recommends `https` or a Tailscale name for a
   computer that moves between networks.
3. **Check server** reads the model list (no inference, none of your data)
   and says how long the server took and how many models it lists. Models
   that are not loaded yet are listed too. A refused address or a server that
   did not answer is explained in plain words (public address, wrong path,
   Seraph's own port, not answering, and so on). Editing the address after the
   check needs a new check.
4. Pick the text model from that list and set the input and output limits,
   the timeout (up to 600 s; the note says a slow model load holds the one
   shared inference slot and delays every other request, NEAR chat included)
   and an optional temperature.
5. Tick the box under the honest label from the backend ("Your own server —
   text is sent unencrypted to `<host>`" for `http`, "… sent over HTTPS to
   `<host>`" for `https`). The box is never pre-ticked, and it is asked again
   whenever consent would not carry over: any change to a slot setting
   (model, input or output limit, timeout or temperature), another address,
   endpoint revision or key, or a revoke. A tick is cleared as soon as any of
   those inputs changes. Without a label in exactly that form, naming the
   address's host, the panel asks for no consent and cannot save. When Save
   is off, a line says why. **Save and use for text** stores the slot.
6. Once the slot is ready, **Test** sends one real request with fixed text
   and shows whether the server answered, how long it took and the model it
   reported. It runs only on your click and waits at most 180 s; the first
   call to a model that is not loaded yet can be slow.
7. **Use NEAR AI for text** moves text back; the NEAR chat setup is kept but
   needs its OK again in the Model card.

The Model card at the top reports the own server when text runs there: "Chat
is on." with the model, the host, the honest label and "No charge — this is
your own server.", or "Chat is blocked." / "Chat is paused. It needs your OK
for your own server." with the plain reason (address changed, model not
listed, not checked, server did not answer, egress revoked, …) and a button
to the server settings. When only last-known settings could be read, it says
"Can't check chat on your own server right now." and never shows chat as on. It shows no NEAR key, model or check controls while text is on the
own server, and **Diagnostics → NEAR slots** hides the NEAR controls of a
slot that runs on the own server. The card follows the own-server chat route
in `/api/runtime/status` (`active_provider_policy: "own_server_only"`, route
"Your own server (`<host>`)"): chat is on only when that route is ready, and
a blocked route shows its plain reason. If the route is missing, the card
uses the slot status from `GET /api/settings/model-fabric` to say why chat is
blocked, but never shows it as on. The cockpit chat status names the same
route and, when blocked, the same plain reason. For either supported text
slot, `/api/runtime/status.model_fabric.inference_readiness` reports the
same chat readiness and slot ID as the effective route (#1484); the
`model_fabric.status` field can still report degraded metadata. The "Where models run" line itself is a settings
statement ("Text is set to your own server at `<host>`"): green only when the
chat route is ready, with the route's reason when it is blocked, and "Last
known: …" when only last-known settings could be read.

The same steps through the API (authenticated operator):

1. `POST /api/settings/model-fabric/own-server/check` with
   `expected_policy_revision` and `base_url` (for example
   `http://gpu-host:18081/v1`; `/v1` is added when the path is empty). Seraph
   resolves the name, refuses public, link-local and Tailscale service
   addresses and its own loopback ports, then reads `GET <base>/models`. The
   model list (parked models included) and the endpoint revision are stored;
   a failed check stores nothing and keeps the earlier list. Checking an
   address other than the saved one keeps the saved slot working; the new
   address's result is used when you save it. An optional `api_key` is used
   for this check only; the saved key goes only to the saved address.
2. `PUT /api/settings/model-fabric` with `own_server`: `base_url`, optional
   write-only `api_key` (or `clear_api_key`), `slot_providers.text =
   "own_server"` and `slots.text` (`model_id` from the list, limits, timeout up
   to 600 s, optional temperature, `data_egress_acknowledged: true`). The
   same shape moves `vision` and `embedding` (see the next section).
3. `GET /api/settings/model-fabric` returns `own_server` with the honest label
   ("Your own server — text is sent unencrypted to `<host>`" for `http`, "…
   over HTTPS to `<host>`" for `https`), the slot status and a plain reason
   that points to Settings → Model. The key is never returned.
4. Optional: `POST /api/settings/model-fabric/canary` with
   `profile_id: "own_server.text"`, `capability: "text"` sends one fixed test
   request and reports whether the server answered and how long it took.

Switching the slot's provider, a re-check that finds new addresses, another
model or a new or removed key withdraws the consent. Saving another scheme,
host or port without a new key removes the saved key. If the server's address
changes after the check, requests are refused with
`own_server_address_changed` until you check again.

While the text slot is on your own server, chat, reports and the Work
verticals (planning, Work Board proposals, Mail and Calendar drafts,
research, guardian opportunities) use it, and repository repair asks you to
allow sending the source to your own server at `<host>`. A chat that cannot
reach the server says so with the host and opens Settings → Model. A Mail
or Calendar draft whose request to your server fails is blocked with that
reason, and nothing is adopted. Every call is recorded at no charge.

### Screenshots and memory search on your own server (ADR-040, #1452 PR 4)

Status: **Partial** until live operator use; nothing is enabled by default.
After **Check server** (above), the Screenshots and Memory search slots can
be set to **Your own server** in the same panel: pick the model from the
server's list, set the limits and timeout, and tick the box under the honest
label ("Your own server — screenshots are sent …" / "… memory text is sent
…", unencrypted for `http`, over HTTPS for `https`). Each slot has its own
consent.

- **Screenshots.** To analyse screenshots there, choose **Vision slot
  (Settings → Model)** under Screenshot analysis (`PUT
  /api/settings/screen-analysis` with `provider: "near_tee"` or
  `"own_server"`; both mean the vision slot, which follows the slot to your
  server). **Test** sends one tiny fixed image. **Check structured output**
  sends one fixed request asking for an answer in a JSON schema: if your
  server follows it, screenshot analysis asks for that schema; if not, or
  until you check, it asks for JSON in the prompt and checks every answer
  strictly. An answer that is not valid fails that screenshot's analysis.
- **Memory search.** The slot has no temperature and a batch size (1 to 64
  memories per request, default 16). It stays blocked ("Run Test for memory
  search first") until **Test** embeds one fixed sentence and records the
  size of the vectors your server returns. That result is kept until the
  model, the server's endpoint revision or the slot settings change; it never
  expires by age, and a later Test that fails (for example while the server
  is down) does not undo it. Memory search then uses a new index that belongs to that
  server, model and vector size; it never searches vectors from NEAR or from
  another server or model. Until the index is complete, recall matches words,
  not meaning. Under **Memory re-index**, tick the box that names your server
  (the host and endpoint revision memory text goes to) and **Start
  re-index**. It runs in the background after chat, shows its progress,
  **Cancel re-index** stops it, and starting again resumes where it stopped.

Through the API: `PUT /api/settings/model-fabric` with
`own_server.slot_providers.vision` / `.embedding = "own_server"` and the
slot (`max_batch_size` is for `embedding` only; `temperature` must be empty
there). `POST /api/settings/model-fabric/canary` with `profile_id`
`own_server.vision` (`capability` `vision` or `structured_output`) or
`own_server.embedding` (`capability` `embedding`; the reply's
`own_server_test.dimension` is the measured size). The re-index uses the
existing `GET`/`POST /api/settings/model-fabric/near-tee/embedding-reindex`
and `/cancel`: with memory search on your own server the status has
`provider: "own_server"` and a `destination`, and a start must send
`memory_egress_destination` equal to `destination.id` (otherwise
`own_server_memory_egress_destination_required` or
`own_server_memory_egress_destination_changed`). `GET /api/runtime/status`
reports every own-server slot under `model_fabric.own_server`.

If the server is down or its address changed, screenshot analysis and memory
search fail with the plain reason; nothing goes to NEAR. Every call is
recorded at no charge.

### Configure the NEAR TEE text slot (ADR-035, #1147 PR3b/PR3c)

Status: **Partial** until live operator use; nothing is enabled by default.
The Model card above covers the usual path. The detailed controls are in
**Settings → Diagnostics → NEAR slots → NEAR TEE · text slot**:

1. Enter the NEAR API key (write-only, stored as `vault:near_api_key`, separate
   from the NEAR text key; only a fingerprint is shown), pick a text model from
   the allowlist (`z-ai/glm-5.3-flash`, `Qwen/Qwen3.8-27B`,
   `deepseek-ai/DeepSeek-V4.1-Flash-1017`, `Qwen/Qwen3.6-35B-A3B-FP8`), set
   maximum input and output tokens, timeout and catalog
   refresh hours (how often Seraph re-reads NEAR's public catalog in the
   background; not an expiry), tick the plaintext acknowledgement and save. Saving and
   refreshing never call NEAR.
2. Press **Run catalog check**. It reads NEAR's catalog record for the model
   only (no inference) and passes only for `providerType=vllm`, attestation
   supported, verifiable, ready, text in/out and enough context. The catalog
   prices are recorded for display; no cost bound is checked (ADR-037). When NEAR's record
   omits `isReady` (as for `deepseek-ai/DeepSeek-V4.1-Flash-1017`), readiness
   is inferred from the vllm, attested and verifiable fields and the slot
   shows "Readiness inferred"; an explicit not-ready flag still fails. The
   receipt does not expire with time; any later settings save needs the check
   again, so re-run it after saving.
3. Press **Run capability check**: three billed, mechanics-only requests
   (text, health, latency) through the shared lane, producing the proofs that
   dispatch requires. Streaming chat and agent tool turns need their own
   `streaming` and `tool_use` checks (the same endpoint); a tool check is
   refused with `near_tee_model_tools_unsupported` unless the catalog receipt
   lists `tools`.
4. Press **Run structured output check** (one billed request) before JSON
   callers such as the task planner, strategist and session consolidation use
   the slot; without a current proof they are blocked before contact, whatever
   NEAR's catalog lists.

These checks are a one-time setup (ADR-035 amendment 2026-11-14, #1178): once
passed they stay valid until the model, a slot setting or the NEAR key
changes; age never blocks the slot. A save that fails does not count as a key
change; a wrong key is caught per request by NEAR's own auth refusal, and the
key binding only tracks deliberate key changes. Settings shows each slot's catalog basis
("setup check at &lt;time&gt;") and when NEAR's catalog last confirmed it.
Seraph re-reads the public catalog record in the background shortly after
startup and then every few hours (at most 6, sooner with a lower refresh
setting). A failed read keeps the last confirmation. If NEAR reports the model
not ready, removed, not attested or otherwise unfit, Settings shows a warning
("NEAR catalog reports &lt;model&gt; not ready since &lt;time&gt;") but requests
are not blocked; a request to a model that is really gone fails on its own
(model echo or provider error).

Reasoning models (the receipt lists `reasoning`, e.g. DeepSeek V4.1 Flash,
GLM 5.3 Flash, Qwen3.8) spend reasoning tokens inside the maximum output:
set it to at least 4096 (Settings shows this hint below that), and at most
8192 when the catalog lists no output limit (DeepSeek at $0.30/$1.20 per
million: 8192 input + 4096 output costs about $0.0074). Capability checks for these models send up to 1024 output tokens.
An answer cut off by the output bound fails as `near_tee_output_truncated`
after its cost settles; raise the maximum output and retry.

The slot then serves text routes such as the end-of-day report, the screenshot
observation digest, the daily briefing, chat (streamed over the WebSocket),
chat-agent tool turns and Cordis `inference.request`, behind the one serial
broker with chat priority over background work. `/api/runtime/status`
`effective_runtime` names `near_tee`, the model and the dated catalog label
only while the slot is the active chat provider, and lists the `streaming` and
`tool_use` check state. Billing is read back after a streamed reply, best
effort within the time left before its deadline; text already shown stays
shown, but a cut-off, echo-mismatched or malformed stream fails the turn after
its cost is recorded. Closing the chat or a timed-out turn ends the stream but still reads
billing back, so the lane is not left blocked. A lightweight chat turn's
deadline sits 2 seconds inside its outer timeout (60 seconds or the configured
chat timeout if lower), shown as `chat_turn_cap` in `/api/runtime/status`; keep
the slot timeout within that deadline. Tool arguments must be strict JSON
objects, and only offered tools may be called. Upgrading to this version
changes the slot's profile hash: re-run **Run catalog check** and each
capability check before use. Report labels read "TEE-hosted per NEAR catalog as of
&lt;time&gt;; NEAR gateway receives plaintext; attestation not verified by Seraph; no
end-to-end encryption". Seraph does not verify attestation and there is no
end-to-end encryption. A missing NEAR billing record leaves the request "not
priced yet" in **Spend history**; it blocks nothing and the answer is
delivered. A model echo mismatch or empty answer has its cost recorded and is
not adopted. Vision and embeddings are described below.

### Configure the NEAR TEE vision slot (ADR-035, #1147 PR4)

Status: **Partial** until live operator use; disabled by default. In
**Settings → NEAR TEE · vision slot · screenshots** (same panel and key):

1. Pick a vision model (`z-ai/glm-5.3-flash`, `Qwen/Qwen3.8-27B`,
   `Qwen/Qwen3-VL-30B-A3B-Instruct`, `deepseek-ai/DeepSeek-V4.1-Flash-1017`;
   DeepSeek's missing readiness flag is inferred from its attested record), set
   limits, tick **both** the plaintext
   acknowledgement and the separate screenshot consent ("screenshots are sent
   to the NEAR gateway in plaintext"), and press **Save NEAR TEE vision slot**.
   Saving one slot keeps the others.
2. Press **Run catalog check**: the vision slot passes only with image input,
   and the receipt records whether NEAR lists structured outputs (JSON schema
   requests) or not (strict prompt-JSON).
3. Press **Run vision capability check**: four billed, mechanics-only requests
   (vision, structured output, health, latency).
4. Optional when the catalog omits structured outputs (DeepSeek): press **Run
   JSON-schema structured output check**. If it passes, screenshots use JSON
   schema requests while that proof is current ("a current capability check
   established JSON schema requests"). If a later JSON-schema check fails,
   JSON schema requests stop and the slot is blocked until a prompt-JSON check
   passes: press **Run vision capability check** (it now runs prompt-JSON) or
   **Run prompt-JSON check**. The reasoning hint shows what a 4096-token
   maximum output costs at the receipt's catalog prices.

Then choose **Vision slot (Settings → Model)** as the screen-analysis provider (choosing
"off" keeps background analysis off while the slot stays configured). The vision
timeout is capped at the background job budget minus the billing window and a
10 s margin (94 s by default). When NEAR starts listing structured outputs, a
prompt-JSON proof needs a new structured output capability check, because that
proof records the request mode; **Withdraw screenshot consent** blocks the slot without removing it.
Screen analysis must stay enabled under the screen settings. Large captures are
re-encoded for NEAR (long side 2048 px, JPEG) without changing the stored file.
Daemon uploads and
screenshot-folder images then queue as **pending**, the existing background
analysis job sends one screenshot at a time (at most 8 MiB, image counted
conservatively against the input limit) below chat priority, and the validated
analysis feeds the screenshot digest and the end-of-day report. Until it
succeeds, a daemon upload's on-device text is the digest content. An invalid
answer, echo mismatch or empty output is recorded as **failed** (cost
recorded); a missing consent, missing or rebound receipt, missing proof or
oversized input is **blocked** with its reason and makes no NEAR contact; a missing billing record
leaves the request "not priced yet" and blocks nothing. The daemon
makes no cloud call; it reads `daemon_cloud_provider: null` from the screen
settings and only uploads. Screenshots are plaintext to the NEAR gateway; the
TEE label is NEAR's dated catalog claim, not Seraph-verified confidentiality.

### NEAR TEE embedding slot and memory re-index (ADR-035, #1147 PR3d)

Status: **Partial and blocked.** The panel's **embedding slot** section shows
"NEAR embeddings stay off until source evidence shows the embeddings and
billing endpoints honour x-no-aliasing (ADR-035)" (`near_tee_embedding_evidence_required`).
No setting, catalog check or capability check can clear this; it needs a
reviewed ADR-035 amendment. Until then the capability check and re-index stay
disabled, NEAR receives no memory text, and recall shows **Recall: lexical**.
NEAR's current catalog record for the model also has no readiness flag, so the
catalog check reports the slot **not ready** even after an evidence amendment;
that amendment must also decide how readiness is handled.

Once the gate is cleared, the operator flow is:

1. In **Settings → NEAR TEE → embedding slot**, pick `Qwen/Qwen3-Embedding-0.6B`,
   set maximum input tokens per request, inputs per request (1–64), timeout
   and catalog refresh hours, acknowledge that memory text is
   sent to NEAR in plaintext and save (saving never calls NEAR).
2. **Run catalog check** (shared with the text and vision slots), then **Run embedding
   capability check**: three billed mechanics requests that also measure the
   vector dimension.
3. Enter a maximum number of memories, acknowledge the memory egress and press
   **Start re-index** (there is no re-index budget since ADR-037). The run
   embeds canonical memory in bounded batches at background priority below
   chat, shows progress (indexed, already current, spent so far), stops at the
   item count or on **Cancel re-index** (a batch already sent finishes and is billed), and
   **Resume re-index** continues from what is already indexed. Recall switches
   to **semantic** only after a run covers every active canonical memory.

After indexing, new memories and recall queries are sent to NEAR. If a new
memory's vector cannot be written, or a memory is created or edited without
one, recall returns to lexical with the reason shown until another run. More
than 10,000 memories cannot be covered by one run, so recall stays lexical
(`near_tee_reindex_over_cap`). Saving one slot never fails because another
slot's consent has lapsed; that slot just shows as blocked.

Vectors are stored locally in a namespace for this provider, model and measured
dimension; older OpenRouter vectors are never mixed in or queried. Changing the
model or dimension needs a new re-index. A missing NEAR billing record during a
run records that batch as "not priced yet" and the run continues; it no longer
ends in `cost_liability` and the shared lane is not held (#1284, ADR-037).

### Configure the OpenRouter route (Epic #736/#775)

OpenRouter is retired (ADR-035): the settings API refuses OpenRouter saves and
capability checks with `openrouter_retired`, and #1484 removed the retired
setup panel and its deep link from Settings → Diagnostics, so the cockpit no
longer shows any OpenRouter control. Retained OpenRouter configuration still
loads and stays readable through the settings payload, and existing costs can
still be settled under Inference accounting. The text below records the
historical setup contract for that retained configuration; its request-cost
bound, deployment ceiling, reserve review and overrun latch no longer exist
([ADR-037](./decisions/037-no-local-cost-limits.md)).

Historically, the operator opened **Settings → Diagnostics → Retired OpenRouter**
(formerly the Model tab's Advanced and diagnostics fold, the Models & OpenRouter
tab, and before that Screenshot/VLM) and used its **OpenRouter setup** section
to save the fixed
`https://openrouter.ai/api/v1` route without editing an environment file. Enter
one qualified `provider/model` ID and explicit upstream allow-list for each
enabled purpose: text, vision, and embedding. Each purpose has its own
capabilities, temperature, output cap, timeout, and request-cost bound; an
absent or disabled purpose has no invented selection or fallback. Text covers
chat, reasoning, reports, and memory synthesis. Screenshot understanding uses
vision; vector operations use embedding. The three profiles share one key,
finite deployment ceiling, lifecycle witness, and serial admission lane.
Persisted controls govern caller bounds on every resolution; legacy environment
controls cannot override a saved v2 slot. Vision and embedding require separate
explicit purpose consent and zero data retention. Fallbacks remain disabled.

The API-key field is write-only. A supplied key is stored through Seraph's
encrypted vault and the response exposes only `credential_configured` and a
short fingerprint plus the non-secret credential reference. Leaving the field
blank preserves the existing server-side reference and fingerprint. Credential
and configuration updates first publish the complete target as revoked, then
install the key and review the existing accounting ceiling/reserve, then
activate the same target only against the exact intermediate revision. A
concurrent save returns HTTP409. Refresh current settings, review retained
edits and acknowledgments, and save explicitly; the browser never retries a
mutation against another backend. An interrupted save remains revoked or
continuity-degraded until explicit reconciliation and re-save. If final
publication is uncertain, credential compensation first reads the actual
configuration and witness; an exact active target keeps its new key. The browser does not retain
the field, and saved configuration and status payloads contain no key value.
With no key, status is explicitly
`configuration_required` and the route is not silently usable. On restart the
backend hydrates a vault-backed credential before resolving the first route;
if the vault is unavailable or empty, the route remains blocked.

Independent review identified malformed saved v2 controls or purpose consent
that could interrupt settings and status reads. Strict validation now reports
`degraded` / `configuration_unreadable`. Reading this configuration preserves
its saved bytes, performs no automatic repair or activation, and makes no
provider request.

Saving and reading setup metadata never call OpenRouter. The existing manual
canary targets an exact enabled purpose profile and returns capability proof,
including measured embedding dimension, without retaining the generated vector.
Status shows each purpose's model, readiness reason, and proof expiry. A
vision-only edit retains an unchanged text profile's proof; queued requests
still recheck the current global policy epoch before contact. Legacy v1 reads
preserve their exact capabilities and existing consent without rewriting files
or manufacturing proofs. A projection incompatible with a v2 slot is visibly
blocked until explicit reviewed save; stored v2 rejects legacy writes with
HTTP409. Local tests intercept provider transport; real availability, quality,
costs, and embedding usefulness remain externally unverified.

#### Daily-use readiness (#1068)

- **Text-route defaults.** A new text route proposes `text`, `tool_use`,
  `structured_output` and `streaming`: direct chat adds `streaming`, agent
  turns with tools add `tool_use`, and planners use `structured_output`.
  Routes saved earlier keep their declared capabilities until re-saved.
- **Context window.** Each route has an optional `context_window_tokens`
  (1,024–2,097,152). When unset, the generated profile declares 65,536 tokens
  instead of `max(max_output_tokens, 4096)`. Stored routes without the field
  keep their exact serialized form; the new default applies when the setup is
  next saved, which also requires proving the route again. The window is an
  operator assertion: it is not checked against the model's real context
  length, so a value above the model's limit fails at the provider instead.
- **Dollar inputs (removed).** The historical setup took a monthly ceiling and a
  per-call request bound, and a charge above the bound latched every further
  call until reviewed. ADR-037 (#1284) removed the inputs, the latch and its
  review; OpenRouter's `max_price` was never sent and `max_tokens` still caps
  output at the route's max output tokens.
- **Proof lifetime and Prove route.** The canary section offers a 1-, 8- or
  24-hour proof lifetime (the backend maximum, published as
  `canary_proof_ttl.max_seconds`). **Prove route** runs one canary per required
  capability plus `health` and `latency_ms`, in order, and stops at the first
  failure. Each canary is a real, billed provider call. The chat composer meta
  line shows `PROOFS nH LEFT`, `PROOF EXPIRED: <capability>`,
  `PROOF FAILED: <capability>` or `PROOF MISSING: <capability>` from
  `/api/runtime/status`.
- **Specific blocked reasons.** A route denial carries the selector code, and an
  exactly bound proof that aged out is reported as `proof_expired:<capability>`
  rather than `proof_missing:<capability>`. WebSocket and REST chat (including
  agent turns wrapped by the agent framework) name the capability and the
  recovery, e.g. Prove route, declare a capability, or raise the context window.
  REST responses add `route_reason` and `recovery_action` beside the stable
  `no_compliant_route` code. Slot status adds `proof_reason`. A denial is
  reported as a preflight block ("No model call was made",
  `remote_outcome: not_contacted`) only when no call of that chat request
  reached a provider transport; an agent turn denied after an earlier step
  called the model is a mid-turn block (`failure_stage: mid_turn_route`,
  `remote_outcome: contacted_before_block`) whose message says earlier calls
  may be billed and their tool actions stand. Only explicit exception causes
  are unwrapped, never an earlier handled route error.
- **Background jobs.** `GET/PUT /api/settings/background-inference` and
  the **Background jobs** card list the scheduled jobs that may call the
  text route (strategist tick, memory consolidation, daily briefing, evening
  review, activity digest, weekly review, end-of-day report analysis,
  screenshot observation digest) with approximate calls/day. All default ON.
  A switched-off job makes no model call and records `skipped` with reason
  `disabled_by_operator` in the scheduler audit and the panel; end-of-day
  reports still run deterministically without analysis. Toggles persist in
  `background-inference-settings.json` in the workspace. It is optional
  canonical workspace state: workspace backup and restore carry it when it
  exists, and an archive taken before any toggle was saved restores with every
  job at its default. An unreadable file
  pauses scheduled model calls and reports
  `background_inference_settings_unreadable`; a single-toggle save is then
  refused (HTTP 409) and the panel asks for every job's value plus an explicit
  confirmation (`replace_unreadable: true`). The `memory_consolidation` toggle
  gates every consolidation trigger (scheduled catch-up, post-response,
  workflow completion, pre-compaction and session end).
  `guardian_opportunity_assessment` (#1112) is an analysis-only toggle: off,
  its tick still closes expired candidates, adopts already-contacted results
  and keeps Unknown handling, but starts no assessment or second attempt; a
  queued candidate keeps `reason_code` `disabled_by_operator` (or
  `background_inference_settings_unreadable`) until its deadline, then closes
  as `assessment_deadline_expired`. A paused tick never overwrites an operator
  cancel (`cancel_requested`, `assessment_cancel_requested`,
  `operator_cancelled`), so after re-enabling, the admission authority check
  still refuses the cancelled row. `screenshot_folder_analysis` (#1112, vision
  route) is a whole-job toggle; pending screenshots wait until it is on again.
  While it is off, the skip is audited once per transition (into the skip, or
  to a different reason) and then at most hourly, because the job polls every
  second; the panel's `last_skip` still updates on every run. Both toggles are
  read when work starts, not mid-call: an assessment whose execution task was
  started before the switch still makes its one call, and a screenshot tick
  already running finishes its current batch. Both are event-driven, so the
  panel shows their basis ("per queued item") instead of a calls/day figure.
  Explicitly outside the toggles: chat title generation (one text call per new
  conversation, chat-triggered) and
  `POST /api/observer/screen-artifacts/{id}/reanalyze`, an explicit operator
  action on one screenshot that runs even while `screenshot_folder_analysis`
  is off.

### Local cockpit interaction boundaries

Paired-channel Task capture ([#1022](https://github.com/seraph-quest/seraph/issues/1022))
is **Partial**:

- **Telegram capture.** With an authenticated capture selection on the existing
  pairing (Settings → Accounts → Telegram), a `/task` message from the paired user and chat
  creates exactly one review-only Triage Task under the selected Goal. The
  provider event id is reserved before creation, so a replay returns the same
  Task, and the same id with different content is refused as `replay_conflict`.
  Messages from an unpaired user or chat are blocked with
  `telegram_identity_not_allowlisted` and create nothing.
- **Telegram controls.** Exact-revision inspect, pause, resume, cancel and "open
  exact cockpit review" act on the captured Task; there is no remote approval or
  replacement attempt. Work continues in the cockpit, where the plan is reviewed,
  edited and promoted as for any Task. A small document attachment enters C6
  quarantine only through the explicit document selection.
- **Voice input: removed.** Seraph has no voice input
  ([#1179](https://github.com/seraph-quest/seraph/issues/1179), operator
  decision 2026-11-14; the operator dictates with their own tool). The
  push-to-talk control, `/api/audio/*`, the audio ingress worker, the
  `audio_ingress_cleanup` job and the audio documentation settings endpoints
  are gone, and [ADR-033](./decisions/033-governed-optional-audio-route.md) is
  retired. The `audio_ingress_jobs` and `audio_consent_grants` tables are kept
  unused with their existing rows; nothing creates or advances them, and they are
  no longer listed as effective grants. Deleting a conversation still deletes its
  historical audio rows. On each start a one-shot best-effort pass removes the
  retired worker's fixed default quarantine directory
  (`realpath($TMPDIR)/seraph-audio`): regular files, then empty directories. It
  never follows or removes a symlink, refuses the whole directory if any entry
  is a symlink or special file, never touches another path, never blocks
  startup, and logs its counts. A stored setup.v3 still saves, but its audio slot
  can never be enabled again (`audio_route_retired`), and no
  `audio_transcription_v1` run can be admitted or contacted. Telegram voice notes
  keep their existing metadata-only, always-degraded handoff record.
- Audio documentation source objects under `.model-fabric/` (historical; the
  acquisition endpoints were removed by #1179, and #1484 removed the retired
  OpenRouter metadata reader, staging and review code behind them) are declared
  cache workspace state: backups and restores succeed with or without them, and
  they are never archived. Their canonical attestation rows stay in `seraph.db`,
  and startup still reconciles settled private staging; that cleanup is the only
  audio documentation code left.
- **Channel signing.** Capture origins and cockpit output links are HMAC-signed
  with a key derived (HKDF, `seraph.channel-capture.v1`) from the workspace vault
  key, so a stock production deployment with only `OPERATOR_AUTH_SECRET_HASH`
  needs no new setting. `CAPABILITY_JOURNAL_SECRET`, then `OPERATOR_AUTH_SECRET`,
  overrides that source when set; the stored password hash is never used. An
  unreadable vault key fails closed with `channel_output_signer_unavailable`, and
  `production_preflight.py` reports it as `channel_signing_key`. Changing the
  source (setting or removing an override, or replacing the vault key) is not
  migrated: earlier capture origins fail closed with
  `channel_capture_origin_changed` and need operator recovery, and earlier output
  links (valid for at most five minutes) fail with
  `channel_output_handle_invalid`. A failed Telegram button control returns
  `telegram_canonical_control_unavailable` and keeps its typed cause in Telegram
  status (`last_error`, shown in Settings → Accounts → Telegram).

Live Telegram delivery, provider operation and native macOS/Safari capture remain
unverified by these provider-free checks.

The managed development cockpit may be opened over local HTTP for text and
operator controls. It never requests microphone access (voice input was removed
by #1179).

Onboarding presents an explicit **Skip onboarding** action in the cockpit, in
the conversation dock and the **More** menu while onboarding is active. It
uses the live WebSocket when available and the authenticated REST profile
endpoint while the socket reconnects; the UI only reports success after one of
those paths accepts the update. If no compliant OpenRouter route is persisted,
chat reports that it was blocked before provider contact and tells the operator
which setup controls are missing. That state does not imply an uncertain
provider outcome and does not trigger an automatic retry.

Home also has a bounded **Your first verified result** journey behind the explicit
**Get your first result** control (the main action when Home has nothing
waiting, a quieter button below the sections otherwise): choose
a deterministic local snapshot or public-source baseline plus snapshot, review
the $0 model cost and finite permissions, queue a typed task through the managed
dispatcher, and explicitly open its independently verified result. Progress is
owner/session-scoped in the existing activity ledger. The public watch starts
with scheduling disabled and is paused after observation. A baseline is not a
material-change dossier; both starters record `no_learning`. This remains
Partial within its declared profile limits. The managed keyless local journey and
artifact digest are verified; live public-source usefulness remains unverified. See
[Guided First Result Setup](./first-result-setup.md) for bounds and recovery.

The production backend's canonical workspace is the host path configured by
`BACKEND_DATA_PATH_PROD`, mounted only as `WORKSPACE_DIR=/app/data`. The managed
maintenance commands resolve that bind before doing any work and fail closed on
missing, symlinked, or ambiguous roots. Container preflight also requires
`SERAPH_PRODUCTION_MOUNT_SOURCE` to match the `/app/data` mount source reported
by `/proc/self/mountinfo`, and requires
`SERAPH_PRODUCTION_BIND_IDENTITY`. Generate the latter after the absolute
`BACKEND_DATA_PATH_PROD` directory exists; it binds the resolved configured
path to its device/inode identity so a different directory on the same device
cannot satisfy the container check. A writable directory or generic volume
alone is not treated as proof of the configured host bind:

```bash
./manage.sh -e prod backup
./manage.sh -e prod restore --archive <archive> --confirm
```

`./manage.sh -e prod identity` prints the redacted digest to place in
`SERAPH_PRODUCTION_BIND_IDENTITY`; it never prints the host path or secret
values. A successful managed `restore` or `rollback` returns the new digest in
`bind_identity_refresh`, and the next managed `./manage.sh -e prod up -d`
refreshes it automatically before Compose interpolation. Direct Compose users
must copy that receipt (or rerun `workspace_cli.py identity`) before starting
the container after an atomic root replacement.

Archives and restore staging are derived siblings of the host bind and are not
active workspace roots. Archives contain checksummed canonical files and
redacted secret metadata; recovery preserves the required vault key but drops
optional integration tokens. The production preflight requires dedicated
`/app/data` mount evidence from `/proc/self/mountinfo`, the configured source
identity match, and the configured path/device/inode identity match. The
backend holds
the same bind-local owner lock for its lifetime so backup and restore fail
closed while writers or the scheduler are active; lifecycle code hard-links
that lock inode into the staged generation before promotion, so the fence
survives the directory rename. Backup and restore reject a source manifest
that omits any declared required canonical path (what every start creates:
the database, `soul.md`, `artifacts` and so on; state written only on first
use, such as `notes` or the model settings, may be absent). An archive made
before model settings existed cannot be restored once an inference provider
has been set up, because the restore must record that consent as revoked; it
is refused and the workspace stays as it is. `rollback` to a generation from
before that has the same limit. So take a new backup after
setting up inference. Once it is set up, a backup without the model settings is
refused, and every backup receipt lists the optional state it does not hold
(`absent_optional_paths`). Before copying the database, `backup` folds SQLite's
write-ahead log into it, so the last writes of a killed backend are in the
archive; if another program has the database in use so that this cannot finish,
the backup is refused. Archives enforce both
per-member and cumulative uncompressed payload bounds. Public lifecycle
helpers require the production maintenance-fence context. No archive holds the
memory vector index or the copies kept for rolling back an extension update;
a restore leaves those directories empty.
Memories themselves are in the database: recall is lexical until you start a
re-index (Diagnostics, NEAR slots). Any other stored derived file blocks promotion. A
rollback brings the previous generation back with its index. Staged operator sessions and durable workflow
authority rows are revoked or blocked before promotion. The current slice
proves deterministic local inventory, archive validation, staged promotion,
rollback journaling, durable status receipts, and provider-independent
maintenance. The owner fence is exercised by a competing subprocess, and
restore journals bind the active, staged, previous, and promoted roots to
device/inode identity; status also blocks when the current root no longer
matches the last successful bind identity. Root replacement, symlink endpoints, archive traversal,
special-file members, and promotion disk errors fail closed while retaining a
recoverable journal. Rollback carries tombstones, revocations, configuration
history, unresolved cost liabilities, and existing target safety rows without
overwriting newer values, alongside session invalidation and workflow
authority blocking into the retained generation. The checked-in drill is an
isolated temporary workspace; it does not prove a live production-data restore
or retention/disk-pressure capacity.

If a restore or rollback is interrupted while it moves the workspace directory
(a power cut, for example), every start, backup, restore and rollback is refused
until `./manage.sh -e prod recover --confirm` finishes it. Do not create the
directory again by hand; if you did, move it away first. Tests end the process
right after each directory move, also with earlier restores on record, and then
recover, and end `recover` itself the same way. A restore or rollback that is
interrupted or fails before that leaves your data and settings in place, and
Seraph still starts; but consent for an inference provider is then revoked, so
give it again in Settings. The next restore, rollback or `recover` removes the
leftovers. The last three generations that can still be rolled back to are kept.
A restore never deletes a backup archive, so remove old archives yourself.

`backup` refuses a workspace with a file at its top level that is not part of
Seraph's state, with a symbolic link, with a name that contains `:` or `\` or that
differs from another one only in capital letters, or with more than 4096 files and
folders, 512 MiB in all, 128 MiB in one file or 32 levels of folders (the memory
index, `cache` and `tmp` do not count and are not archived). It says why, and names a file it refuses for its name or
place. Files that agents create at the top level are refused for their place: move
them into `artifacts` or `notes`.

`restore` and `rollback` go back to an earlier state of the same install. They keep
the current record of inference spending, so they need this install's own readable
`seraph.db`, and they are refused when it is missing or damaged. An archive with
such a record is also refused on a new install. Archives contain no vault key. For a
lost disk or a new machine, keep your own copy of the whole workspace, the lifecycle
directory (`docker-data/prod/workspace-lifecycle` in the checkout unless you set
`SERAPH_WORKSPACE_LIFECYCLE_PATH`) and `.env.prod`, made while Seraph is stopped.
Put them back at the same absolute paths: the spending record is bound to the path
of the workspace, and at another path it is blocked.

If you copy a workspace to another disk after a restore, the `restore-*` folders in
`<workspace>.backups` no longer match it, and the next restore is refused. Move those
folders away; they can no longer be rolled back to.

## Historical develop topology

The following topology describes the pre-#775 `develop` baseline and remains
in the repository as migration evidence. It is not an active route on this
branch and must not be used as setup guidance for the OpenRouter-only phase.

```text
Seraph frontend       http://127.0.0.1:3001
  -> Seraph backend   http://127.0.0.1:8004
  -> GPU VLM wrapper  http://192.168.1.26:8001
  -> GPU model server http://192.168.1.26:8000/v1
```

The historical ADR-004 target placed the core on the GPU host and used a
paired Mac edge. ADR-008 supersedes that fixed placement with an
operator-selected macOS or Linux core host. Historical GPU services
were reached over documented HTTP APIs. `ssh jupyter` is an administrator path
for inventory and maintenance, not application transport or a required tunnel.

## Run The Current App

For a single-command local profile install, upgrade, or uninstall (`#1323`), use
`scripts/install_local.sh`:

```bash
./scripts/install_local.sh --install --dry-run   # validate prereqs & paths with zero mutations
./scripts/install_local.sh --install             # create .env.dev (0600) if absent & sync backend
./scripts/install_local.sh --upgrade             # online-safe SQLite backup, preserve env/data, sync
./scripts/install_local.sh --uninstall           # remove managed runtime caches; keep workspace & env
```

It checks Python 3.12+, `uv`, and Node.js `^20.19.0 || ^22.12.0 || >=24.0.0`
plus `npm` (`--skip-node-check` skips Node/npm for backend-only headless
installs), rejects symlinks on workspace/backup/env/venv/logs/launchd paths,
never overwrites an existing `.env.dev` without `--yes-overwrite-env`, never
prints or sources secret values, and never silently curl-pipes missing
prerequisites. On macOS, `./scripts/install_local.sh --install-launchd` writes
an XML-escaped `~/Library/LaunchAgents/quest.seraph.local.plist` bound strictly
to `BACKEND_BIND_HOST=127.0.0.1` with zero embedded secrets or ambient
environment values (remove with `--uninstall-launchd`; pass `--launchd-dir
<path>` to write without calling `launchctl`). This manages local dev
`manage.sh -e dev local run` only; it does not provide code signing,
notarization, remote auto-update, or a production `launchd` unit.

```bash
cp env.dev.example .env.dev
./manage.sh -e dev local up
./manage.sh -e dev local status
```

Open `http://127.0.0.1:3001` for the cockpit and
`http://127.0.0.1:8004/docs` for API documentation. Stop with
`./manage.sh -e dev local down`.

In a managed development shell, use `./manage.sh -e dev local run` and keep the
foreground session open while verifying live behavior. Direct `uvicorn`, Vite,
or detached child-process launches are not the supported lifecycle path. A
hand-run `uvicorn src.app:create_app --factory` starts nothing and answers every
request with `503 application_not_composed` (#1211).

The backend settings object also reads the repository `.env.dev` directly
unless `SERAPH_SETTINGS_ENV_FILE` names another file (empty means none).
The compose files and the dev launcher never set it; the native production
host (`./manage.sh -e prod host`) sets it empty. The backend test suite sets it
empty, removes settings variables other than `WORKSPACE_DIR` from its
environment, and runs in `TZ=UTC`, so neither a checkout's `.env.dev` nor a
shell that sourced it can change a test result.

Useful probes:

```bash
./manage.sh -e dev local status
./manage.sh -e dev local workspace-status
curl -sS http://127.0.0.1:8004/health
curl -sS http://127.0.0.1:8004/api/runtime/status
curl -sS http://127.0.0.1:8004/api/settings/artifact-storage
```

Production has two supported installs. The **native host** install below is
the recommended one: agent commands run in the bubblewrap sandbox (ADR-038).
The Docker install also runs agent commands in the sandbox when the
seraph-backend AppArmor profile is loaded on an AppArmor host (see Agent
commands and Docker). For a
production compose configuration, inspect the same receipt before starting the
backend:

```bash
python3 backend/production_preflight.py --env-file .env.prod --format json
./manage.sh -e prod up -d
./manage.sh -e prod health --format json
```

`/health` is the core process check. `/api/runtime/status` is the authenticated
runtime receipt and may report inference `configuration_required` while the
local core remains healthy. The preflight's inference receipt names NEAR TEE
(ADR-035, #1398): the NEAR key and slot models are Settings, so it reports them
as `settings_owned` and fails the static configuration only on an extra route
(a fallback or a loosened retired-OpenRouter pin). A leftover retired
local-model variable (ADR-040) creates no route: it is listed by name under
`ignored_retired_env` and never fails the check. A live provider or host receipt requires a separate
operator-approved probe and is outside this offline launch check.

The managed health command is a read-only, keyless release-gate collector. It
writes a redacted JSON receipt to the canonical workspace under
`operator-receipts/epic-736-health/` and reports stable exit codes. It checks
OpenRouter policy, remote admission, durable/guardian/security/memory/evolution
source contracts, and the absence of configured local inference routes. It does
not call OpenRouter, a GPU/VLM service, Whisper, Piper, or a connector. Live
provider, embedding, edge, voice, and Telegram evidence is reported as
`skipped`/`degraded` until a separately authorised canary supplies a receipt;
those omissions never become a superiority claim.

The bounded #920 profile adds **Send neutral Telegram notice** in the current
task's inspector, available with the installed reviewed program revision.
Pair the operator/chat and grant Telegram transit consent in
**Settings → Accounts → Telegram → Details** first (numeric user and chat IDs, write-only bot token,
grant/revoke transit consent, unpair over the existing `/api/telegram` API). Explicit status review sends enum metadata; exact denial and cancellation
use current canonical authority. Sensitive approval and recovery remain in the
cockpit. Unknown delivery requires visible outbox recovery or an explicit fresh
notice that retires old controls. The provider-free adapter is **Partial** and
does not prove live Telegram; the [owning reach contract](./04-presence-and-reach.md#paired-telegram-task-controls-branch-local-920-partial)
records the bounds and validation surface.

Production API access is authenticated with a server-side, single-operator
session. Generate a PBKDF2 password hash in the backend environment, store it
in the deployment secret store as `OPERATOR_AUTH_SECRET_HASH`, and set
`DEPLOYMENT_ENVIRONMENT=production`, `OPERATOR_AUTH_COOKIE_SECURE=true`, and
the exact operator host/origin allow-lists. The raw password and session cookie
must never be placed in browser configuration or logs. A manual provisioning
and login receipt is:

```bash
cd backend
uv run python -c 'from src.auth.service import encode_secret; print(encode_secret("REPLACE_ME"))'
curl -c /tmp/seraph.cookies -H 'Origin: https://cockpit.example' \
  -H 'Content-Type: application/json' \
  --data '{"password":"REPLACE_ME"}' \
  https://api.example/api/auth/login
curl -b /tmp/seraph.cookies -H 'Origin: https://cockpit.example' \
  https://api.example/api/auth/session
```

For a private LAN cockpit, replace the production host and origin allow-lists
with the exact LAN hostname/IP and browser origin (for example,
`seraph.lan,192.168.1.50` and `https://seraph.lan`). The same boundary is
enforced for unsafe HTTP requests and WebSocket upgrades. An authenticated
operator may use model-fabric setup and canaries from that configured LAN
boundary. Loopback is not an authentication shortcut: without a configured
credential every API route stays locked unless the explicit local no-login
mode below is enabled.

The login/session/refresh/logout endpoints are the canonical provisioning
surface for the current single-operator deployment. Host headers with ports
such as `127.0.0.1:8004` are normalized against the configured allow-list.
Unauthenticated API requests fail closed; the explicit unauthenticated bypass
is accepted only by test configuration. A WebSocket rechecks the session at a
bounded interval and closes when the session is revoked or expires. The cockpit
now gates protected UI startup on `/api/auth/session`, provides a login form,
and returns to login after a revoked or expired session. When no server-side
credential is configured it shows the PBKDF2 provisioning command and keeps the
core locked until the managed backend is restarted. Browser API requests use
credentialed cookies across the local frontend/backend ports; raw passwords and
session tokens never enter frontend state. Multi-operator identity ownership
remains outside the current single-operator boundary.

### Native host production (#1138)

`./manage.sh -e prod host ...` runs the production backend on the host instead
of in Docker. [Development Status](./STATUS.md) lists what is tested and what
has not been tried on a real install:

```bash
cp env.prod.example .env.prod   # once; then set the paths, auth hash and origins
./manage.sh -e prod host build  # the only step that installs anything
./manage.sh -e prod host preflight
./manage.sh -e prod host up     # status | logs | down [--force] | run | unit
```

Create the `BACKEND_DATA_PATH_PROD` directory yourself, owned by the user who
runs Seraph and with mode `0700`. Paste the password hash between the single
quotes of `OPERATOR_AUTH_SECRET_HASH=''`: it contains `$`, which the shell would
otherwise expand, and the preflight then refuses to start. `host up` needs `lsof`
and `curl`: it reports success only when the process it started owns the port
and answers `/health`. A second start or a `host build` during a start is
refused, and the other way round. Write each allowed origin exactly as browsers
send it: lower case, and no `:443`. Production,
native or Compose, serves no API schema or docs pages (`/docs`, `/redoc`,
`/openapi.json`).

- **Build.** `host build` runs `uv sync --locked --no-dev` in `backend/`,
  `npm ci && npm run build` in `frontend/` with only `VITE_API_URL=/api`, and
  the reviewed Cordis build, then writes a content stamp
  (`frontend/dist/.seraph-host-build.json`: hashes of the lockfiles, the
  frontend sources and the Cordis package, no time). It refuses while any
  production backend runs (its PID file, the systemd unit, or a held workspace
  owner lease), and while `frontend/.env*` files other than `*.example` exist,
  since Vite would build their values into the cockpit. It installs into this checkout's `backend/.venv` without dev
  dependencies, so use a separate checkout for production rather than a
  development one. On Linux, create that environment with a system or
  python.org Python 3.12 first
  (`uv venv --python-preference only-system --python 3.12 backend/.venv`);
  `host build` then keeps it. Some Python builds that uv downloads lack
  functions the agent-command sandbox needs (`python_build_unsupported`).
- **One backend.** The [managed entry](#managed-entry-1210) runs one worker that
  serves `src.app:create_app` on `127.0.0.1` and
  `PROD_HOST_BACKEND_PORT` (default 8003), with no reload and forwarded headers
  trusted from loopback only. The address is not
  configurable; the worker starts its Cordis child and agent-command
  sandboxes itself. Its environment holds only `PATH`, `HOME`,
  `USER`, `LANG`, `TZ`, the keys `.env.prod` defines (never `LD_*`, `DYLD_*`,
  `PYTHON*`, `NODE_OPTIONS` or `GCONV_PATH`), then the same overrides Compose forces plus
  `SERAPH_SETTINGS_ENV_FILE=` (so `.env.dev` never loads), `SERAPH_HOST_MODE=native`,
  `SERAPH_FRONTEND_DIST`, loopback `BACKEND_BIND_HOST`,
  `OPERATOR_AUTH_TRUSTED_PROXY_IPS` and `FORWARDED_ALLOW_IPS`. Logs go to
  `logs/seraph-host-backend.log`, the supervisor's PID to `pids/seraph-host-backend.pid`.
- **Cockpit.** The backend serves `frontend/dist`: `index.html` at `/`
  (`no-cache`), hashed files under `/assets/` (immutable), other top-level
  build files, and `index.html` for any other `GET` outside `/api`, `/ws`,
  `/health` and the API docs. No login is needed and these routes sit outside
  the interface gate, so the cockpit loads while the HTTP interface domain is
  blocked; the Host allowlist still applies; dot files and symlinks are never
  served. Cockpit responses forbid framing (`Content-Security-Policy:
  frame-ancestors 'none'`, `X-Frame-Options: DENY`). On any `https:` page the cockpit uses a same-origin API and
  `wss://<host>/ws/chat`; the `:8004` shortcut is only for plain-HTTP
  loopback pages (the dev stack).
- **HTTPS ingress.** Seraph never terminates TLS. Run an ingress on the same
  host (Caddy, nginx, Tailscale Serve) that proxies `https://<origin>` to
  `http://127.0.0.1:<port>`, keeps `Host`, sets `X-Forwarded-For` and
  `X-Forwarded-Proto: https`, and passes WebSocket upgrades on `/ws/`. In
  native mode the backend refuses `/api` and `/ws` requests that did not come
  through it with `403 https_ingress_required` (a WebSocket is closed with
  1008); `/health` and the paired-edge daemon ingress (POST, no cookie, node
  credential) are exempt. A forwarded request without `X-Forwarded-For` is
  refused with `ingress_forwarded_for_required`; the forwarded client address
  replaces the loopback peer, so a remote browser is never "local". An ingress on another machine is
  not supported in this version.
- **Preflight.** `host up`, `host run` and `host preflight` first refresh the
  bind identity, then run `production_preflight.py` with exactly the backend's
  environment. Native mode keeps `operator_auth`, `canonical_workspace` and
  `channel_signing_key`, replaces the container mount check with
  `canonical_workspace_host` (absolute, no symlink, owned by this user, not
  group/other writable, matching the bind identity), and adds
  `lifecycle_directory`, `workspace_owner_free` (a non-blocking try of the
  owner lease), `settings_env_file`, `https_ingress_config` (secure cookie,
  `https://` origins covered by the host list, loopback-only bind and proxy
  trust, no local no-login), `not_in_container`, `host_build` and
  `python_runtime` (backend `.venv`, Python 3.12+). Any of these failing blocks
  the start. `process_sandbox` and `cordis_runtime` are reported as `degraded`
  with their typed reason and never block it.
- **Sandbox.** On Linux agent commands run in the bubblewrap view; if the probe
  fails (no bwrap, too old, user namespaces denied), command tools answer
  `process_isolation_unavailable:<reason>` before any approval and everything
  else runs. On macOS agent commands run in the Seatbelt sandbox (#1129).
  Seraph never changes kernel or AppArmor settings.
- **Refusals.** `-e dev host` points to `-e dev local`; `-e prod local` names
  both production paths. `host up` refuses inside a container, while the
  Compose `backend-prod` container runs, or when another process holds the
  owner lease (the lease is the real guard). `host up` and `host down` refuse
  while the systemd unit is active and print the `systemctl --user` command.
- **Stop.** `host down` sends SIGTERM to the supervisor only, so the backend's own shutdown
  stops sandboxed commands and releases the owner lease in order, then waits
  for it to exit with no deadline and reports whether the lease is free.
  `--force` SIGKILLs the whole process tree and waits until it is gone.
- **Backup, restore, rollback.** The `-e prod backup|restore|rollback|
  accounting-*` commands are unchanged and work on the same
  `BACKEND_DATA_PATH_PROD`. While any production backend holds the workspace
  (the native PID file, the systemd unit, or a held owner lease, which also
  covers Compose) they refuse with "stop it first"; `host status` reports the
  same three signals; for a backup while it runs, use the
  running backend's in-process backup (`POST /api/runtime/maintenance/backup`).
  After a restore or rollback the next `host up` re-derives the bind identity.
  These commands use the checkout's own Python once `host build` has made it,
  so an old `python3` on `PATH` does not matter.
  Upgrade: `host down`, `backup`, check out the release, `host build`,
  `host up`.
- **Docker to native.** `-e prod down`, `host build`, `host up` on the same
  `BACKEND_DATA_PATH_PROD`. The Docker backend runs as root, so the
  checks of `host preflight`, `host up` and `host run` may find files that
  belong to another user; they print the exact `chown` for the operator to
  run. `manage.sh` never runs `sudo` or `chown`.
- **systemd (Linux).** `host unit` prints a user unit (`ExecStart="<repo>/manage.sh"
  -e prod host run`, quoted so a path with spaces works, `KillMode=mixed`,
  `Restart=on-failure`, no environment lines; it writes and enables nothing).
  systemd's user `PATH` often lacks the Node the Cordis runtime needs (asdf,
  nvm, Homebrew), so set an absolute `CORDIS_NODE_PATH` in `.env.prod`; the
  unit header names the Node found when it was printed. Start on boot needs
  `loginctl enable-linger`, which Seraph never runs. Seraph adds no restart or
  stop timing; systemd's defaults apply. `KillMode=mixed` means a stop signals
  only the server first, as `host down` does, and systemd then ends anything
  left over. There is no launchd file for prod yet.

### Local single-operator mode without login (#1161, branch-local)

On the #1161 branch, one operator running Seraph on their own machine may opt
out of the password with `OPERATOR_AUTH_LOCAL_NO_LOGIN=true` in `.env.dev`
(default `false`; never enable it in a committed environment file). Startup
refuses the mode with a named error unless all of these hold:
`DEPLOYMENT_ENVIRONMENT=development`; neither `OPERATOR_AUTH_SECRET` nor
`OPERATOR_AUTH_SECRET_HASH` is set; the test bypass is off;
`BACKEND_BIND_HOST` names a loopback address (the managed
`./manage.sh -e dev local` launcher exports `127.0.0.1` beside its
`--host 127.0.0.1`); and the Host and Origin allow-lists each contain a
loopback entry. The managed worker and the management-only server bind their socket
first, so there the check reads the real address and `FORWARDED_ALLOW_IPS`. Any other
server serves nothing since #1211 (every request answers `503 application_not_composed`),
and the check still fails closed on its command line: it accepts only a
`uvicorn` (or `python -m uvicorn`) invocation with an explicit loopback
`--host`, at most one worker (`--workers`, `UVICORN_WORKERS`,
`WEB_CONCURRENCY`), no inherited `--fd`/`--uds` listener, no non-loopback
`UVICORN_HOST`, and loopback-only proxy trust (`--forwarded-allow-ips` /
`FORWARDED_ALLOW_IPS`, so `*` is refused). `uvicorn.run(...)` entry points
and gunicorn are refused because their bind is
invisible to the process. The per-request checks below remain the enforcing
boundary. Docker development is not supported because container peers are not
loopback.

Every request is still checked. The peer must be loopback, and every hop in
`X-Forwarded-For`, `X-Real-IP` and `Forwarded` must be loopback too
(`403 local_peer_forbidden`). The Vite dev server proxies `/api` and `/ws`
with `xfwd`, so if it is exposed on a LAN (for example
`SERAPH_DEV_SERVER_HOST=0.0.0.0`) the remote client's address reaches the
backend and is refused instead of appearing as the loopback proxy. A browser
request marked `Sec-Fetch-Site: cross-site` is refused
(`403 cross_site_forbidden`), which covers Origin-less no-cors GETs and image
loads; only the paired selected-text companion's exact closed ingress is
exempt. `Host` must be in
`OPERATOR_AUTH_ALLOWED_HOSTS` and itself a loopback name, so configured LAN or
`test` names are refused; state-changing requests and the WebSocket handshake
need an `Origin` from `OPERATOR_AUTH_ALLOWED_ORIGINS` with a loopback host, and
any `Origin` a browser sends on a safe request must pass the same check. This
blocks cross-site pages and DNS rebinding (the Vite dev server additionally
rejects unknown Host headers).

A friendly local name such as `http://seraph.localhost` (a local reverse proxy
in front of the Vite server) is opt-in. RFC 6761 reserves `.localhost`, and
browsers resolve every such name to loopback without asking DNS, so the
no-login Host and Origin checks treat a well-formed `<label>.localhost` name
as loopback, but only after it matched an entry the operator listed: the
Host check needs the name in `OPERATOR_AUTH_ALLOWED_HOSTS` and the Origin check
needs the exact origin in `OPERATOR_AUTH_ALLOWED_ORIGINS`. There is no
wildcard: listing `seraph.localhost` does not admit `other.localhost`, and
lookalikes such as `localhost.evil.com` or `evil-localhost` are refused even
when listed. Add the origin (`http://seraph.localhost`) and, because the
`/ws` proxy keeps the browser's Host, the host (`seraph.localhost`). The
defaults list no such name. Startup still needs a plain loopback entry in each
list, and the peer, forwarded-hop and bind checks still accept only
`localhost` and loopback addresses.

Requests resolve to one persisted local operator root: an ordinary
`OperatorSession` row with an `operator:root:*` principal, the normal operator
grants (not the test-bypass identity) and a bound `OperatorIdentity`. It has
no bearer token and no expiry, is created once and is reused across restarts,
so conversation, Work, browser and WebSocket ownership stay stable and the
existing revocation watches poll it like any other root. Owner-scoped reads
and durable owner fences recheck that the request's root is still current; a
password request proves this with its bearer hash, and the local root proves it
with its row marker, which no cookie can hash to and which retirement rewrites.
Every current-root and owner fence accepts that marker only while the mode is
on, so a stale local context is refused as soon as the mode is switched off.
Goals, Work board tasks, routines, memory records and ownership recovery
therefore resolve under the local root exactly as under a password session
(#1175). Login, refresh,
logout and ownership credential changes (enroll, recovery-code rotation,
forget-device, identity revoke) answer `409 local_no_login_active`. When the
mode is later switched off, the root has no authority (session, principal and
WebSocket checks refuse it) and the next startup revokes it; re-enabling binds
a new root to the same live identity, so earlier work is reachable through the
read-only ownership recovery contract rather than revived authority.
Capability-journal and attachment-receipt MAC roots in this mode derive from
the workspace vault key, never a password hash.

Startup records an `operator_auth_mode` audit event with `local_no_login=true`,
the principal and the declared bind, and `/api/runtime/status` exposes
`operator_auth: {mode, local_no_login, login_required}`. `/api/auth/session`
adds `auth_mode: "local_no_login"` and `local_no_login: true` only in this
mode, so the password contract is unchanged. The cockpit gate goes straight
into the cockpit with a visible **No login (local only)** badge (also shown in
Settings in place of Refresh/Sign out) and offers no login or setup screen.

**Risk:** any local process, browser extension or page that passes the
loopback, Host and Origin checks has full operator authority, including model
inference, capability execution and artifact transfer. A loopback reverse
proxy that drops or rewrites `X-Forwarded-For` (unlike the managed Vite proxy)
would let its remote clients appear local, so do not put any other proxy in
front of the backend in this mode. Use it only on a
single-user machine you control; production and test configuration are
unchanged and still require their credential or explicit test bypass.

In every mode, an `AuthFailure` that a route or service raises after the
middleware is answered by an app-wide handler with its reason code and a typed
status, never a 500 (#1175): session verdicts and a rejected
`ownership_proof_invalid` `401` (as at login), boundary and
ownership-proof refusals `403`, `recovery_record_unavailable` `404`,
`auth_not_configured` `503`, and other ownership/recovery state conflicts
`409`. Routes that already map their own failures are unchanged.

On the #895 corrective branch, a refresh rotates only the bearer hash while
retaining the active `OperatorSession.id` and absolute expiry. The retired hash
is stored in a revoked tombstone and cannot authenticate or become an owner.
Login, session, and successful refresh receipts expose
`ownership_continuity=stable` or `legacy_rebind_required` plus the explicit
`ownership_recovery_action`. A stable value means the same active owner remains
current across bearer refresh; logout, idle/absolute expiry, and a new
independent login still revoke or isolate the prior scope under the existing
contract. Existing pre-corrective replacement rows are reported as blocked
recovery: historical grants and approvals are not restored, and the cockpit
keeps an accessible notice directing the operator to review and recreate work
in the current scope. A separate audited recovery design is required before
historical scopes can be migrated.

The #900 ownership implementation adds a separately reviewed private continuity
credential and exact read-only recovery contract, described in
[Operator ownership and recovery](./19-operator-ownership-and-recovery.md).
Availability requires the installed reviewed program revision; it never restores prior grants,
adopts ambiguous legacy history, or substitutes a retired execution root.

The task inspector also exposes local, goal-scoped
[evidence working sets](./task-evidence-working-sets.md). Citation references are
revalidated against canonical records and verified artifacts before inspection
or explicit model-context adoption. Exact selected historical records remain
read only, and historic/private source egress remains blocked for the generic
strategist purpose. Availability requires the installed reviewed program revision;
provider usefulness remains externally unverified.

`/api/runtime/status` and `/api/settings/artifact-storage` are the active
operator receipts. They expose the effective OpenRouter route, consent,
allow-list, budget and admission state. A
configured key or model is not evidence that a live provider route is healthy.

Cockpit reads do not queue behind another SQLite writer (#702). Every
authenticated request still checks revocation and both session expiries; the
sliding idle-expiry touch and the expiry-revocation write wait at most 250 ms
and are otherwise deferred (touches then pause for 2 s), so the session is not
extended that time and an expired session still fails closed. Other storage
contention during authentication answers a retryable 503 `auth_storage_busy`
(a WebSocket handshake closes with 1013), not a 500 or a login-forcing 401. `/api/runtime/status` reads the accounting ledger without
the writer lock and takes it only to persist a newly observed accounting
period; admission still re-checks the ledger under that lock. Native
notification reads write only when an expiry or binding transition is due and,
while the lock is held, present that transition as terminal until it persists.
Chat turns and the memory panes check canonical memory tombstones in a
read-only snapshot and take the writer lock only to re-apply one after a stale
restore (#1074); one guardian-state build checks once, and its snapshot cache
write waits at most 250 ms. Forgetting a memory's text (delete/export
tombstone, redacting forget, restore redaction or tombstone reapply) also
removes its rows from the `<workspace>/lance` vector store at rest: the rows
keyed by the memory id and its `embedding_id` are removed from every
namespace by writing the remaining rows as a new table version and pruning
every older version, so no data file keeps the text (#1119). Every lance
write in the backend process (add, re-index upsert, delete, purge) is
serialised by one lock, so the purge's cleanup never removes the data file of
an add in progress. The canonical row carries a durable `derived_vector_purge`
marker with a per-mark token: `pending` in the forgetting transaction, and
`covered` only after the purge, and only if the token is unchanged (a row
marked again meanwhile stays `pending`). A failed purge stays `pending`, is
reported as `not_covered` (logged once per distinct failure), and is finished
by the next forget, restore, tombstone reapply, backend startup or NEAR
re-index. A reconcile with nothing to reapply never purges, so ordinary
recall does no vector-store work. Forget receipts report this field; an archive-only forget keeps
restorable text and reports `not_covered`. Side effect: `add_memory` stores
near-identical text once and gives later memories the same `embedding_id`,
so forgetting one of them also deletes the vector the others share. Their
canonical text is untouched, but their semantic recall falls back to lexical
recall (the NEAR namespace is marked incomplete) until a re-index. Expired queued insights and pending approvals are
never shown as active; their cleanup is best-effort on read. Diagnostic audits
emitted by reads and idle daemon polls wait at most 250 ms and are otherwise
retried in the background, not dropped (empty polls are audited once per worker
per 5 minutes); write-path and inference-policy refusal audits keep the normal
wait. Write transactions that hold the lock for 1 s or more are logged with
their call site.

## Current Capability Summary

**Shipped foundations:** the browser cockpit, FastAPI backend, conversation,
goals, memory and guardian state, settings, scheduler jobs, approvals, activity
and audit views, tools and workflows, artifacts, reports, extension adapters,
screen-observation storage, and VLM integration points exist on `develop`.

**Partial:** long-horizon guardian behavior, durable execution, isolation,
cross-surface identity, selected voice/messaging channels, and outcome-first UX
need Epic #736 milestones. Existing canaries or deterministic receipts do not
make those product capabilities complete.

### Operator work board (Epic #864 M6)

The M4 work-board slice adds an authenticated, single-operator Kanban surface
under `/api/work-board`. Seraph's SQLModel/SQLite workspace remains the
canonical task store; `WorkflowRunState` remains authoritative for execution,
leases, attempts, effects, checkpoints, and unknown external outcomes. A task
card can therefore show `Triage`, `Todo`, `Ready`, `Running`, `Blocked`,
`Review`, `Done`, or `Archived` while its durable workflow receipt remains the
execution evidence.

Review and handoff actions require a current owner session, the latest fenced
attempt, and an independently verified readback containing a stable artifact or
readback identity plus the producer's verification timestamp. A generic worker
summary cannot complete a card. Expired review cards require the named
reviewer's renewal path; unknown external effects require reconciliation and
are never replayed automatically. Manual Specify and Decompose requests are
provider-governed proposals that remain staged until operator acceptance; a
missing route or authority is visible as a blocked recovery state.

#### Typed general tasks (#997)

Available on the installed `develop` revision containing
the independently reviewed [#997](https://github.com/seraph-quest/seraph/issues/997)
merge. This section describes the intended post-merge contract; it does not
establish model quality or complete the later interpreter and specialist-child
work in [#998](https://github.com/seraph-quest/seraph/issues/998) and
[#999](https://github.com/seraph-quest/seraph/issues/999).

The Work panel accepts ordinary intent, an owned Goal, requested output and
explicit limits. The operator does not author tool-specific forms to request a
task. Planning requires separate model-egress acknowledgment and the existing
current policy, consent, capability and inference admission checks. Since #1284
([ADR-037](./decisions/037-no-local-cost-limits.md)) there is no task or group
dollar allowance: call counts, step limits, deadlines and wall time stay. A
create request that still sends `max_cost_microusd` is accepted and the field
is ignored; stored task envelopes keep their recorded values and still verify. The canonical `general_task_planner` consumer uses the text
purpose, interactive workload and priority, `OPERATOR_INPUT` provenance, and
`text` plus `structured_output` capabilities. It uses the existing durable
inference accounting owner. Evidence content, credential references and tool
permission declarations are excluded from its model messages; unavailable secret
redaction blocks planning.

`POST /api/work-board/general-tasks` captures the server's current typed tool
descriptor snapshot and creates one ordinary `WorkBoardTask`. Its bounded plan
and input share an immutable private artifact. Repeating the same owner-scoped
request returns the same card without contacting the planner again. A valid
proposal remains in Triage for review. Invalid model output remains an editable
Triage card with a visible proposal error and no task execution Root. Missing
authority, route or consent returns the current blocked reason rather
than silently selecting a fallback.

`GET /api/work-board/general-tasks/tools` reports descriptors, their digest and
excluded tools with reasons. `GET /api/work-board/task-types` lists the kinds of
task Work's **New task** menu offers; see
[Work: one New task menu](#work-one-new-task-menu-1368). `GET /api/work-board/tasks/{id}/plan` reads the
owner's plan and acceptance state. `POST /api/work-board/tasks/{id}/plan` edits
the same unattempted Triage card using exact task and plan revisions; it stages
a new immutable artifact and revokes the previous binding. The existing promote
action accepts only the reviewed current revision. The inspector keeps
acceptance unavailable while edits are unsaved. Plans contain at most sixteen
closed typed steps, literal inputs and declared dependency pointers; they carry
no executable expressions or permission grants.
Admission also proves that each registered output satisfies its step contract
and that the final step satisfies the requested output contract. Even equal
schemas require an inhabited, known safe supported contract; unsupported unique
array cardinalities block before effects. Regex matching permits only literal
ASCII patterns with optional start/end anchors, the exact SHA-256 pattern and
the native HTTP(S) URL prefix pattern. Other patterns and patternProperties
are rejected before matching, including finite enum/const candidates and input
validation. Incompatible contracts remain editable proposal errors.

Accepted work uses the existing dispatcher, `WorkflowRunState`, leases, fences,
effect journal and verified readback. Current owner, Goal, evidence, strategy
binding and descriptor policy/revision are checked before admission and each
step. Native tools retain current approval, audit and secret wrappers; MCP tools
require a complete trusted typed contract and current connection revision.
Task MCP output requires a finite schema and a bounded owned transport: raw
response bytes are capped before SDK/result JSON parsing, with strict depth,
node and serialized-output bounds. Oversized contacted output retains its
unresolved effect and cannot be adopted as an artifact or automatically retried.
The current task adapter requires a stateless inline identity-encoded MCP
response; sessionful, compressed or deferred responses and GET resumption are
blocked through the existing capability/recovery surface.
While a task guard is active, an oversized outgoing POST on that same MCP
connection is rejected before contact because its request binding cannot be
decoded within the bound. This can also reject a concurrent oversized
interactive POST; ordinary bounded interactive calls and other connections
remain usable. Without an active task guard, this outgoing restriction is inactive.
Unavailable or changed contracts block execution. An unknown contacted effect
is retained for reconciliation instead of automatic replay. Successful output
is a bounded private artifact with physical hash readback, and the card enters
Review. Completion records an explicit no-learning result; task success alone
does not update canonical memory.

A mediated tool approval pauses the same durable Root only after the existing
approval wrapper proves it has not contacted the tool. The card shows its exact
pending approval and original deadline. The exact unconsumed pending or already
approved request is bound without
changing its arguments, scope, fingerprint or expiry. One existing SQLite
writer commits that binding, the no-contact checkpoint/readback, paused Root
and blocked open attempt together. An interruption rolls the whole wait back;
an approved row without the wrapper proof is insufficient to recover a wait.
Approval alone does not queue work. The owner explicitly continues the current
task and plan revisions, original
attempt, approval, workflow revision and fence. Generic paused-job resume cannot
cross this wait. The canonical writer checks the current approval, policy,
inputs, descriptor and already verified physical outputs, then reacquires the
same attempt with a new lease fence. The tool wrapper consumes the approval
once immediately before contact. Expired, denied, revoked, stale or uncertain
bindings retain a visible recovery block.

Isolated API-to-dispatcher receipts exercise genuine current native file reads,
durable accounting, acceptance, physical artifact readback and restart replay.
Actual local MCP fixtures also exercise the current approval wrapper and
same-attempt continuation, including consecutive approvals and rejected stale,
revoked, uncertain or physically changed output bindings.
The planner HTTP response is intercepted inside the test: these receipts make no
external provider call or spend and make no usefulness or quality claim.

#### Bounded native task interpreter (#998)

**Intended Shipped scope after reviewed merge:** available on the installed
`develop` revision containing the independently reviewed
[#998](https://github.com/seraph-quest/seraph/issues/998) implementation merge.
It extends the typed task contract above. The existing Python dispatcher and
managed `local run/up/down/status`
lifecycle remain the execution owner. The optional Cordis host does not execute
this interpreter; [#1007](https://github.com/seraph-quest/seraph/issues/1007) owns
the later bridge migration.

Acceptance starts one bounded native parent and actual typed tool children.
Dependency inputs come from physically verified private child artifacts.
Admission, tool contact, approval continuation and final assembly recheck the
original Root, Goal, input binding, current policy and canonical task/attempt
fences. Verified child outputs remain separate from the parent's final readback;
only verified final assembly sends the card to Review. Artifacts remain private,
and execution records `no_learning` without a canonical-memory write.

Planning and any bounded continuation share the original accepted inference
group, call allowance and absolute deadline (no dollar allowance since #1284).
Only acknowledged planning can continue after a verified result; manual
zero-call plans do not contact a model. Private tool inputs and output bodies do not enter
continuation messages. A paused edit uses the existing full-Plan replacement
contract through `/plan/revise`: only unadmitted rows are editable, while every
admitted, started or completed row must remain unchanged. Editing stays paused
and does not renew leases, attempts, fences, permission or deadlines.

The inspector exposes safe Pause, Resume and Cancel for native task work.
Pause requires verified quiescence; an active or unresolved original callback
blocks it. Resume continues the original uncontacted remaining work. Tool
approval binds the exact original child and manifest; explicit continuation
uses that same child attempt once under the original deadline. Missing or stale
bindings and historical root-only tool intents require reconciliation.
Restart can recover the same admitted, unclaimed child or assemble already
verified outputs. Running or Unknown effects cannot be replayed.

Cancel fences further admission and late output adoption immediately. The card
shows `pending` while the original callback remains unresolved, then
`callback_closed_outcome_debt` if its actual closure leaves an uncertain effect.
`fully_cancelled` requires positive original closure and no effect debt. When
the original Future physically returned and its output was already verified,
cleanup can settle debt using the same source-retained original root, exact
original intent, canonical call and artifact readbacks, and literal private
output bytes. This grants no new execution and adopts no parent output. A
settings change can still permit that cleanup read from the original root only
with its source witness. Missing, foreign or tampered evidence, a changed
original-root inode, or uncertain callback closure retains debt. Lease expiry
and process absence do not establish safe cancellation; they retain visible
Unknown recovery. A repeated cancellation
returns its original action receipt without renewing execution. Protected
history has fixed capacity reserved before contact; exhausted history rejects
admission early rather than losing space for cancellation and closure receipts.

Typed MCP discovery uses the stock client's original advertised input and output
schemas. The trusted declaration must exactly match the bounded closed input
schema, and current connection/policy identity remains bound at approval and
contact. Unsupported or changed metadata blocks the tool visibly. The
[three-tool integration journey](../../backend/tests/test_general_task_native_full_journey.py)
exercises actual file read/write, stock MCP JSON-RPC discovery and one approved
operation through an owned local HTTP transport, with physical private output
readback. [API recovery tests](../../backend/tests/test_general_task_native_dispatch_api.py)
cover paused full-Plan edits, original-child restart, held-callback cancellation,
original returned-readback cleanup after a workspace settings change,
full reserved history and corrupt-evidence recovery;
UI tests (`GeneralTaskPanel.test.tsx`, retired in #1627; legacy `GeneralTaskPanel.tsx` and `GeneralTaskPanel.partial.test.tsx` removed in #1607)
cover exact control bindings and truthful cancellation states. These isolated
Linux receipts make no external provider call or quality claim. The contract is
OS-agnostic; native macOS execution remains unverified.

#### Bounded specialist delegation (#999)

**Intended Shipped scope after reviewed merge:** available on the installed
`develop` revision containing the independently reviewed
[#999](https://github.com/seraph-quest/seraph/issues/999) implementation merge.
It extends the accepted native task contract above, using the same Python
dispatcher, canonical Work cards and governed inference accounting owner.

An accepted plan can invoke the fixed `specialist_delegate` tool. The server
reserves the original parent/step association and publishes a real specialist
Work card with an immutable private input. Both cards expose reciprocal
navigation after canonical publication. This is informational lineage, not a
dependency edge or permission: Attempt/job identities are labeled reserved
until the existing dispatcher actually claims them. Missing or foreign cards
remain unavailable through the existing owner-filtered inspector.

When the parent has an accepted reviewed task method, the authenticated private
specialist reservation revalidates that parent's original immutable method pin.
The child executes its narrower server-reserved plan and allowed tool subset,
without selecting a fresh general method or inheriting the parent's full tool
sequence. Original owner, Goal, callback/fence, request and handoff bindings
remain mandatory. Ordinary public task admission still selects the current
method and requires its complete reviewed sequence; caller-supplied lineage
cannot authorize a narrowed plan.

The original group permits at most two active and four retained specialist
children and one specialist depth; a specialist cannot delegate recursively.
Planning and execution share the original task's allowance of at most twelve
inference calls and absolute deadline; delegation sums steps and calls, not
cost (no dollar allowance since #1284). No child obtains a new inference lane,
approval, Root or call allowance from its lineage. Selected
execution evidence is copied into a bounded private handoff under current
producer, Goal and owner checks. The child consumes that sealed copy; it does
not regain an arbitrary source path or inherit credentials. Changed source or
Vault metadata, missing or altered copied artifacts and unrelated pointers
block the governed use.

Proposal publication, specialist planning, stop compilation and partial-review
cost readback each use three private indexed queries: one-row checks for missing
or invalid classification,
then at most thirteen original-group rows to detect overflow beyond twelve.
Released, settled and Unknown history remains included; original evidence,
group, owner, Root, ordinal and deadline bindings still determine authority.
Canonical startup strictly classifies legacy rows in batches of at most 128;
malformed or unsupported evidence stays invalid for fail-closed admission.
Historical financial membership seals retain their original typed defaults and
field presence; migration neither normalizes retained evidence bytes nor reseals
existing journals. The private lookup
hint is not a grant or integrity seal against arbitrary direct database edits.

The stopped workspace CLI accepts the old schema and its sole added private
hint column for backup/restore and continuity readback. Restore leaves that hint
NULL; canonical startup migration must classify it before governed accounting
is ready. Other unexpected columns still fail closed.

**Ledger verification (#1086).** Reserve, contact, settle and status reads no
longer load or re-hash the deployment ledger. Each reservation stores a private
derived `ledger_row_digest` of its financial content. The account record holds
running totals (open bound by state, settled amount by period, per owner and
rows per period; totals schema version 2 dropped the former overrun set, #1284),
and the `v2:` account digest covers that
record plus the ordered root of every stored row digest. A hot writer checks the
external witness, recomputes that root and the account digest, verifies every
row it reads or changes against its digest before resealing it, and admits only
against the sealed totals. Since #1284
([ADR-037](./decisions/037-no-local-cost-limits.md)) ledger continuity is
display-only: deleted, inserted or re-sealed rows, totals edits and a witness
rolled back behind the database are detected on the next operation, but do not
block inference. The writer reseals from the rows present (row digests,
totals and witness), appends a `history_gap` entry (reason and time) to the
account's settings history and logs a warning; the request then proceeds. The
reseal is sealed by that writer's single final persist, so the witness is
written once per transaction and never ahead of a transaction that rolls back;
a writer that refuses after resealing discards the reseal, and the next writer
reseals again. At most 16 gap entries are kept (the first and the latest). The
accounting snapshot reports `history_verified: false` with `history_gap_since`
(the first gap), and **Spend history** shows "Spend history may be incomplete
since &lt;date&gt;". It does not return to `true`. A database behind the witness
(the witness names a newer revision or another deployment, for example an
older database restored under a newer witness) is never resealed: its missing
writes may record a started provider contact, so every writer refuses with
`accounting_continuity_unavailable` until `accounting-reconcile` replays the
retained checkpoint for one interrupted commit or the latest ledger is
restored. A content-only edit to a row no operation touches is found by full
verification. That re-validates every row's evidence, key, content digest and
the totals. It reads one database snapshot on a worker thread without the
writer lock (#1095), so no writer waits for it: first in startup recovery,
before any writer; then after a commit once 256 ledger writes
(`FULL_VERIFICATION_WRITES`, about 85 requests) followed the snapshot the last
pass read, one pass at a time; and every 10 minutes from the
`inference_ledger_verification` scheduler job, which finds an edit while nothing
is written. Every workspace CLI tool also verifies in full. Such an edit is
therefore unnoticed for at most 256 ledger writes plus those committed while
the next pass runs. The age of the last pass never makes a writer wait or
fail. A pass that fails, or cannot read its snapshot, is checked again under
the lock, where it reseals and records a history gap. Invalid group evidence, or
a row that no longer loads, is never resealed: the pass logs it, any operation that reads that row refuses,
and the check repeats after another 256 writes. A writer itself reads the
whole ledger under the lock only when its own bounded check fails (a
hand-edited or damaged database, or a restored one whose witness does not
match) and once after an upgrade that changes the ledger format. The rare
writers and readers (recovery, settings saves, denial quiescence, research
funding, rebind and cancel, research readback and the research claim check)
use the same bounded verification as the hot writers: they read rows by id or
by job. Recovery loads only open requests of running jobs without a live lease,
and research cancel only its own group's open requests, so unpriced requests do
not add up. A request whose job row is gone is skipped; startup logs a warning
naming each `reserved` or `contact_started` one (at most 20), because a near-text
one keeps its owner at `near_owner_outstanding_limit`. Research readback verifies without
the exclusive accounting lock, as status reads do. When that fast proof fails it
proves again in a serialized transaction, so a writer that was just committing
costs it no full check; only a real failure reads the whole ledger. The programme lineage check
takes each row's programme from its digest-covered admission evidence, so an
edit to the unsealed run row is refused rather than hiding that row. Consumer
reads outside the accounting writer path (opportunity runtime, research
snapshot and close-out, repository source recovery) only classify job or
display state; they are not digest-checked and never admit a provider call. The scoped reads cannot be emptied either: a general-task group read
must return exactly the sealed member count for that group, a discovery
programme read the sealed count of discovery-service rows, recovery and
research cancel compare the number of open requests per state with the sealed
count (an edit that keeps those numbers equal on a request they do not load is
recorded by the next full verification), and the near-text
outstanding check reads a sealed per-owner count of `reserved` and
`contact_started` rows (an unpriced row no longer counts), so hiding a row by editing its
lookup key, owner, job, state or runtime path is still counted or recorded as
a history gap. Startup recovery
migrates a v1 ledger forward after its full v1 check (checkpoint with no
operations); v2 is forward-only, and an older build reports
`accounting_continuity_unavailable` for a v2 ledger. Since #1284 startup
recovery likewise verifies version-1 totals and reseals them as version 2; an
older build refuses version-2 totals, so rolling the application back needs a
database from before the upgrade. The deployment binding and the
provider-policy record are still verified and still block
(`accounting_deployment_binding_unavailable`,
`provider_policy_continuity_unavailable`): they are a consent fence, not a cost
limit. `accounting_continuity_busy` (two writers contending for the lock) stays
a transient retry. Restored rows without a
stored digest are fully verified and backfilled before they are trusted.

Private handoff publication discovers at most twelve distinct specialist
callback identities from validated original-group reservations, then checks each
through an exact unique run-identity lookup. Original owner, Root, callback kind,
reservation, current delegation and narrowed envelope checks remain mandatory;
unrelated same-Root job history is not scanned. The existing full Vault
fingerprint still scales with all secret rows and bytes. These bounded lookups
do not make the entire publication path independent of global workspace size.

The parent enters a durable wait rather than holding an active callback while
the child works. Reconciliation uses the original protected reservation and
actual child execution/readback. Restart can continue that retained wait or
adopt already verified physical child output without launching another child.
Only verified parent assembly reaches Review. A failed sibling retains the
successful child's private output and visible original accounting; it does not
convert partial work into successful final assembly. Outcomes record
`no_learning`; task or child success does not update canonical memory.

Cancel on the original root fences the complete original direct/specialist
descendant set and further output adoption. Held pause also stops admission;
it provides no new resume bridge for uncertain work. Original callbacks,
Unknown effects and contacted cost liabilities stay visible. A stop receipt,
lease expiry, absent process or reserved child identity does not prove positive
callback closure. Existing original-source closure and accounting readbacks
remain necessary for reconciliation; the partial-review action cannot supply
them or renew execution.

For eligible stopped work, the GeneralTask inspector shows producer-issued
verified specialist steps and exact private output references. Inspect each
selected artifact through the existing artifact inspector, then explicitly
acknowledge the remaining effects and accounting debt. Opening that inspector
alone is not a successful physical-readback claim. The existing task action
`accept_partial_results` binds the original task revision, Attempt, workflow,
manifest and plan revisions, selected steps and one UUID idempotency key.
The server physically verifies those selected outputs and records an immutable
`SpecialistPartialResult.v1` review artifact without changing the original
Task/Attempt, stop state or callback closure. This metadata review can occur
after the original execution cutoff; it grants no new contact.

Accepted selections remain **partial review pending debt**, never full task
success. The display separates the historical unresolved jobs/effects at
acceptance from current unresolved job, effect and cost-operation counts and
current cancellation state. Even zero current counts or later genuine stop
reconciliation cannot make that decision a full-success result or authorize
resume. An uncertain POST retains its exact original request for explicit
reconciliation; there is no automatic retry or new selection. Exact replay
after restart still requires the current authenticated paired owner before
stale-revision handling. Foreign or recovered read-only access cannot accept
or replay private decisions; changed selections, stale source and mismatched
bindings require inspection and recovery.

[Native specialist journeys](../../backend/tests/test_specialist_delegation_runtime.py),
[copied evidence tests](../../backend/tests/test_specialist_evidence_runtime.py),
[durable wait tests](../../backend/tests/test_specialist_durable_wait.py),
[stop tests](../../backend/tests/test_specialist_stop.py) and
[authenticated partial-review tests](../../backend/tests/test_specialist_partial.py)
exercise actual production owners and private physical outputs with only the
final approved model/MCP transports scripted. The
partial UI tests (`GeneralTaskPanel.partial.test.tsx`, removed with the legacy `WorkBoardPanel` in #1607)
cover inspection, exact replay, owner changes and truthful historical/current
debt display. These isolated Linux receipts make no external provider call,
quality or general callback-recovery claim. Native macOS execution remains
unverified. The optional Cordis bridge remains separately owned by #1007.

The [reviewed-method specialist journey](../../backend/tests/test_specialist_reviewed_method.py)
completes a real native source task and its operator review, derives and accepts
its signed method, then executes a new parent under that immutable pin. Both
narrower children reach Done with distinct physical outputs; the new parent
reaches Review and still awaits its normal operator completion. Legitimate
continuations retain each callback's exact admitted revision and digest from
the verified finite consecutive revision manifest; the executed step must equal
the final frozen step and its private inputs must match current dependency
resolution. Missing revisions or altered source bytes block lesson eligibility.
Method compatibility uses detached descriptors from the genuinely started
dispatcher registry when available, with stage and final-writer rechecks. Those
descriptors describe compatibility only and grant no execution authority.

#### Bounded execution evidence (#917)

The existing task evidence inspector can bind an exact reviewed packet for
execution with a separate unchecked acknowledgment. This grants no model
egress, external permission, approval or dispatch. Eligible sources are current
owner/Goal canonical operator facts and verified browser, evidence-dossier or
local-report outputs; each artifact producer binds only its matching consumer,
as specified by [ADR-014](decisions/014-bounded-evidence-dependencies.md).
Current source, Root, Goal, task and packet bindings are checked before new use,
including each browser subrequest. Mail and Calendar evidence remains private
inspection only and cannot become an execution dependency or generic model
context through a purpose flag.

Read-only affected-task inspection changes nothing. A separately reviewed
bounded impact page can pause stale pending work while preserving running,
completed, Review and other blocked tasks. Explicit replacement binding clears
only the exact evidence pause to Todo; it preserves executor inputs, attempts
and deadlines and does not approve or dispatch. Reload inspects retained exact
requests without automatically resending them. Historical terminal replay
remains readable after a correction without granting new use or adoption.

Specify generation stores the protected actually-used source snapshot. Only
the original native job's exact verified generated-advisory-output readback can
settle that proposal for reconciliation or acceptance; a generic successful
effect cannot. Proposal acceptance binds the exact canonical prepared input to
the same task, and pending input binding is displayed separately from dispatch
readiness. A generated proposal is advisory output, not execution of its task.
The isolated October 3 operator journey exercised governed generation,
acceptance, native browser readback, future artifact use, correction, safety
pause and explicit rebinding with no learning. Model and public HTTP responses
were intercepted and nonlocal sockets denied; live provider quality remains
unverified. These receipts establish the bounded profile; availability requires
the installed reviewed program revision.

Epic #864 M5 adds a candidate from a verified task outcome only after
independent readback. The candidate keeps its task, attempt, workflow, artifact,
goal revision, content digest, provenance, confidence, and supersession evidence.
Accept, edit and accept, reject, and rollback are operator actions; only an
accepted candidate writes canonical memory. Failed, weak, unverified, or
irrelevant outcomes record `no_learning`.

Epic #864 M6 can draft a versioned declarative procedure from an operator-
selected, verified research task and its linked verified follow-through task.
The preview binds the source tasks, attempts, artifacts, readbacks, owner,
session, goal revision, and fixed capability steps. Operator acceptance and the
existing capability-pack review and activation lifecycle are required before
reuse. Each invocation gets fresh goal revision, grants, approvals, budget,
tasks, jobs, and readback. If a run needs publication, the operator inspects an
exact same-card preview, approves it through Pending approvals, and resumes the
same durable routine parent. The card reaches Done only after independent
readback.

Availability of these bounded work-board profiles requires the installed
reviewed program revision. They do not claim full Hermes parity, autonomous
execution, memory superiority, or production readiness.

### Communication preparation (#1016)

**Intended Partial scope after independently reviewed merge:** this describes
the source branch for [#1016](https://github.com/seraph-quest/seraph/issues/1016).
Availability requires its implementation merge in the installed `develop`
revision. The existing Python lifecycle owns this composition; configuration
alone does not make Mail or Calendar ready.

In the private Mail review or Calendar event selection, explicitly add current
sources to communication preparation. Choose the same current owned Goal,
review the selected sources, then prepare one bounded task. Since #1284
([ADR-037](./decisions/037-no-local-cost-limits.md)) there is no source or
communication dollar allowance; a request that still sends
`max_cost_microusd` is accepted and the field is ignored, and the call count
and cutoff stay. Each reschedule candidate requires its selected meeting source. Existing
source-specific model consent and grants must remain current. The accepted
original task invokes the actual native Mail reply-draft and Calendar meeting-
preparation owners sequentially under its original shared inference group,
reserved limits and absolute cutoff. Internal source tasks cannot be promoted
or retried as independent work. Private source bodies do not enter the general
task planner; a new authority generation does not renew original reservations,
Unknown costs, attempts or effects.

Open the current private communication plan from its Work card. Its closed
five-field value contains exact source references, up to five reply drafts,
five meeting preparations, three reschedule proposals and bounded unresolved
questions. Drafts and briefs come from physically read-back original native
outputs. The encrypted aggregate is privately read and revalidated under the
current owner, Root, Goal, task and source permissions. Source drift hides only
affected entries and keeps their blocker visible; loss of Root or Goal authority
hides the whole private value. Historical recovered selection is read-only
metadata and grants no private-body access or fresh execution. Generic Calendar
readers remain root-only; the specialized private aggregate reader does not
expand their authority.

Select only the actions wanted, inspect each fresh exact native preview and
approve each independently. **Validate selected independent exact approvals**
checks an inert `ActionBundle`; it performs no effects and grants no collective
approval. Execute through each action's existing native controls. Mail follows
[ADR-016](./decisions/016-exact-gmail-reply-send.md): one exact send and independent
sender-Sent readback, which does not prove recipient delivery. Calendar follows
[ADR-019](./decisions/019-exact-calendar-reschedule.md): one conditional owned-event
patch and independent exact-event readback. A changed source, recipient, body,
connection or event invalidates the affected action; a conflict does not erase
another action's verified result. Unseen calendar occupancy remains unresolved
and grants no broad free/busy read.

Response loss keeps the original operation Unknown, with no automatic send,
patch, reversal or replacement. Use the original action's finite read-only
reconciliation controls. A separate current RecoveryGoal/read grant can observe
the original effect only while its original Root remains authorized and owned
transport closure is established. It cannot regrant the old write, change its
deadline or settle historical cost liability by observation. An unconfirmed
task admission retains its exact request in the current owner session's memory
for explicit reconciliation; it does not create a replacement automatically.
Preparation and actions explicitly record `no_learning`. Feedback must use a
separate governed lesson proposal.

The private view states the retention limit: access expiry does not delete
artifacts. **Clean up aggregate private plan** deliberately requests cleanup
at the exact current task revision. Only verified physical absence clears it
as deleted; unresolved deletion or response loss stays visible and retains the
original cleanup request for explicit reconciliation. Authoritative access
denial discards the private view without claiming deletion. Cleanup removes only
the encrypted aggregate, preserving original Mail drafts, Calendar briefs and
immutable approvals/effect history under their existing owners. Original
Calendar preparation briefs remain bounded local plaintext with private file
modes; aggregate encryption does not migrate that storage. No automatic TTL
deletion exists. Same-user filesystem replacement between the final inode check
and unlink remains a residual race; no atomic conditional unlink is claimed.

The [native composition journey](../../backend/tests/test_communication_native.py)
uses actual isolated authenticated tasks, source callbacks, encrypted physical
readback, separate native Mail/Calendar effects and literal provider readbacks,
with scripted inference only at its owned transport. The
communication UI tests (`CommunicationPlanPanel.test.tsx`, retired in #1627)
cover independent selection, stale authority, response loss and cleanup states.
Current Linux validation still retains unresolved native process crashes
(ordinary exit 139 and guarded exit 245); one debugger run passing 24 tests does
not resolve them or establish runtime readiness. Only verified cleanup has a
captured authenticated API wire receipt; unresolved cleanup has service and UI
coverage. Live provider usefulness, native macOS execution and model quality
remain unverified.

### Task lesson drafts (proposal-only)

The supported proposal-only **Learn this** path is provider-free. It accepts an ordinary
completed or failed task with a verified current attempt and recorded native
tool steps or an exact current formatter capability contract snapshot. The
formatter draft preserves its registered identity, version and typed contract
digests; it never copies the task's JSON input or output. The source-discovery
endpoint returns the authoritative task
revision, attempt, references and Goal scope. An ordinary text correction can
draft a closed `TaskMethod.v1`: an existence check before using the source,
a verified-readback check, or preservation of source attribution. Unsupported
corrections and missing method receipts return explicit `no_change`; they are
preserved as private correction evidence and do not become executable steps.

The Inspector separates the observed outcome, explicit correction and inferred
draft, and displays the exact old and new method. `ResearchStrategy.v1` and
`TaskMethod.v1` are closed data schemas; candidate input cannot install tools,
change permissions, runtime limits, providers or credentials. Candidate content
is a private artifact; the existing `MemoryProposal` owns the inert review row,
and `EvolutionRuntime` records only content-free lesson receipts. Neither a
successful task nor a failure creates a positive preference vote. Changes to
the task, Goal, run, receipts or method steps block the old preview.

Automatic proposals require a separate per-task opt-in bound to the original
current operator, task intent and Goal revision. Enable and disable require the
exact authoritative policy revision; a stale request cannot overwrite a later
consent change. The terminal dispatcher callback
reauthenticates that exact Root without renewing it. Automatic creation uses only
the finite missing-source failure rule and is limited to two durable proposal starts per UTC
day across the owner; consent renewal does not renew that cap. It performs no
inference, source-body projection or trace egress. The callback is bounded to
five seconds and cannot undo an ordinary task's committed result. Private
staging runs off the event loop in a single retained worker. Timeout stops
proposal progression, records a content-free outcome for the exact original
attempt even after Root revocation, and retains staging capacity until the
actual worker finishes. Thread cancellation is never treated as cleanup.
After restart, recovery requires proof that the original process ended and
checks the exact private artifact; it records no-change and releases the
original slot without making a proposal. Replays and recovered starts still
count toward the daily cap.
Linux recovery uses the original kernel boot/process identity. macOS uses the
fixed native boot-session UUID and exact PID start seconds/microseconds; a
missing PID or failed native read remains unknown. A same-process retained
worker can complete even when native witness acquisition is unavailable.
Unknown restart witnesses retain capacity and expose `restart_witness_unknown`;
manual lesson review remains available. Native macOS execution was not verified
on the Linux validation host; finite ABI and recovery fixtures cover its contract.
Automatic outcomes have content-free, original-owner task events; source
discovery returns the latest matching outcome, including no-change, cap and
failure states. Automatic completion uses the canonical proposal and task event
receipt and performs no evolution-file work. Explicit inspection or manual
request replay repairs a missing evolution receipt off-loop from the canonical
proposal without another daily-cap charge; mirror work is capped at 1 MiB and
4096 entries. The canonical proposal remains inspectable if this advisory mirror
is oversized or unavailable; readback exposes a degraded mirror status and
preserves its existing bytes for recovery through the evolution owner.
Model reflection remains unavailable because no existing consent authorizes task-trace
egress. No model call or spend is needed to draft a supported lesson.

Generic memory acceptance rejects `task_method_proposal.v1`; a draft alone
never changes task execution. Isolated local checks establish these mechanics,
not learned quality or general usefulness.

The actual authenticated formatter-to-lesson failure journey is verified on the
implementation host: bubblewrap exits with `Failed RTM_NEWADDR: Operation not
permitted`, process cleanup is proven, no formatted output is adopted, and an
explicit correction creates an inspectable private inert method. The positive
formatter journey remains blocked by that host sandbox limitation; this receipt
does not establish successful formatter execution or lesson quality.

### Reviewed task methods

The [#1001](https://github.com/seraph-quest/seraph/issues/1001) capability is
available on `develop` revisions containing its independently reviewed milestone
merge. Earlier revisions require that merge; implementation-branch receipts do
not establish their availability. [ADR-028](./decisions/028-reviewed-task-methods.md)
defines the accepted boundary.

In the existing Task Inspector, inspect the original source, observed method,
explicit correction and exact typed candidate before accepting or rejecting it.
Acceptance atomically writes a signed canonical pattern and a signed active
selection for the stable operator, exact Goal revision and task family. Each
scope admits at most 16 immutable accepted versions; exhaustion requires review
and does not evict history. Current authority, source receipts, signatures and
selection revision are checked again by the canonical writer. A recovered login
can inspect an explicitly selected Goal but cannot adopt or roll back its method.
Missing, stale, revoked or tampered state is visibly blocked; it cannot silently
select baseline. A demonstrably never-selected scope retains ordinary baseline.

A subsequent general task applies supported registered tool sequences and
finite source-existence, verified-readback or attribution guards through its
existing PlanSpec, approvals and native execution. Fixed formatter capability
steps remain inspectable but unsupported for adoption by that consumer. An
explicit structured research candidate requires a completed research-dossier
task and verified original native output. When the server verifies that source,
the existing Task Inspector offers bounded research fields for query templates,
source preferences, evidence fields, draft sections and stop conditions. Review
the original Task, Attempt, Goal revision, source references and observed receipt
in both the private draft and canonical review; adoption requires an explicit
acknowledgment. Preparing a candidate stays inert. Reopening a known candidate
reads that original candidate, while an uncertain preparation requires explicit
reconciliation of the same request. Public discovery applies its approved
query templates, source preferences, evidence fields, draft sections and stop
conditions within the original finite programme grant. Research dossier itself
continues to use its explicit baseline. Candidate JSON cannot install tools,
grant permissions or change providers, budgets, credentials or runtime limits;
it is excluded from generic recall, prompts, semantic indexing and generic M5
selection.

**Rollback to baseline** changes future selection. An already admitted task or
discovery retains its original immutable version while current authority and
source remain valid. Tombstones, explicit revocation, changed Goal/source state
or expired original grants block the next owned boundary. Rollback does not
renew a contacted job, grant, deadline or allowance. The Inspector retains the
literal previous version and source for review.

Provider-free Linux receipts cover authenticated review, actual completed native
general-task source and subsequent physical output, and actual research-dossier
source followed by public discovery using its approved strategy. They also cover
future baseline after rollback, original-pin continuation, read-only recovery,
source/signature/selection tamper and revocation before contact. Scripted final
transport proves these mechanics; learned quality, provider usefulness and
native macOS execution remain unverified.

### Reusable general procedures (#1002)

**Shipped in `develop` through [#1053](https://github.com/seraph-quest/seraph/pull/1053):** the
flow below requires an installed revision containing the complete
[#1002](https://github.com/seraph-quest/seraph/issues/1002) milestone. Earlier revisions
do not acquire it from branch-local receipts. The existing Python/FastAPI
owners and React Task Inspector implement this
[ADR-028](./decisions/028-reviewed-task-methods.md#reusable-general-procedures-v3)
boundary; no Cordis bridge or migrated agent loop is required or implied.

Complete and review an ordinary general Task, then use its Inspector to inspect
the original source for a reusable method. The server checks the latest ended
Attempt, complete original native steps, original producer contracts and actual
verified readbacks. It offers only safe ordinary scalar fields. Name the fields
you want to supply on future invocations; fixed ordinary inputs and symbolic
typed dependencies remain unchanged. A mixed research/file/registered-MCP
journey can retain the original dependency from read output to write content
without saving the source body as a literal or default. The browser action is
fixed to the original extract/html mode. Unsupported, unclassified or forbidden
input prevents saving the entire journey, with a reason in the Inspector.
Older completed Tasks without original producer pins show
`source_contract_review_required`; run a fresh eligible Task rather than trying
to certify historical receipts with current code. Their ordinary execution and
the existing v1/v2 procedure flows keep their original contracts.

**Save** creates a private immutable inert proposal. It does not activate a
method, install a tool or publish a package. Inspect its original Task/Attempt/
Goal revision, complete seven-field plan, producer-offered parameter schemas
and source receipt, then separately accept or reject the exact candidate in the
existing canonical method review. Acceptance signs an immutable M5 version and
the general-family selection for that operator and Goal revision. Up to 16
accepted versions fit one exact scope; capacity exhaustion requires review and
does not evict history. The typed artifact is bounded to 64KiB with full Vault
and secret/authority checks; generic M5 prose retains its 2,000-scalar limit.
Method JSON remains excluded from generic recall, indexing and prompts.

The accepted Inspector shows the exact current version, digest and pointer
revision, declared parameters and bounded version history with source Task
navigation. Invoke the **current** reviewed version by supplying every declared
fresh value, selecting the current owned Goal/revision and explicit finite
execution limits. No previous parameter value is silently supplied as a default.
History inspection alone cannot activate or invoke a noncurrent version.
The server independently reconstructs and compares the full plan, fixed inputs,
dependencies and output contracts; missing fields, wrong literal types, changed
producer versions or undeclared changes are blocked.

Invocation creates and selects a new **triage Task**. Inspect it and explicitly
**Promote** it through the normal Work Board flow. The existing durable native
runtime owns new jobs, Attempts, deadlines and cost limits, and requests current
native effect approvals. The saved method carries no old Root, permission,
credential, allowance, approval or contacted-effect identity into execution.
Revocation and stale Goal/source state still stop the next owned boundary.
Exact same-key retry can recover only the original Task under the exact current
pin, pointer revision and whole request. Changed values or a different method
under that key conflict; retry cannot create a second Task or renew old limits.
After an uncertain response, explicitly reinspect the method before continuing;
the Inspector retains the original publication key within the current session
and blocks further invocation until that inspection completes.

**Disable general-task method selection** affects the entire operator/Goal-
revision general family. It selects a signed baseline, blocks new method
invocations and preserves source Tasks and version history. **Activate** is a
separate review action restoring only the exact previously reviewed pin.
**Rollback** restores the exact eligible previous signed version, or explicit
baseline when none is available; inspect the resulting current pointer before
invoking again. Existing admitted work keeps its original immutable pin and
current authority checks. **Delete** requires explicit canonical tombstone
confirmation. It withdraws a matching current selection and blocks that version
at future and in-flight boundaries. The deleted Inspector shows safe version,
digest, pointer, history and tombstone ID/time without candidate content or
execution controls; source Tasks, effects and audit remain inspectable.

Provider-free Linux validation covers the complete original mixed native journey,
save/adopt/fresh invocation and physical changed output, distinct current
approvals, restart, same-key conflict and lifecycle readback. Focused producer/
native checks (36), consumer regressions (66) and UI checks (64) passed in their
named implementation receipts; these are separate local proof runs, not a
single end-to-end browser run. UI responses come from the actual native journey.
Only final HTTPS service responses were scripted, with external sockets and
inference denied. Local mechanics are proven; learned improvement, live provider
usefulness and native macOS execution remain unverified. The milestone passed
final independent cumulative review and merged through #1053.

### Reviewed procedures v2 (M6 #889) {#reviewed-procedures-v2-m6-889-branch-local-target}

[ADR-015](./decisions/015-reviewed-procedure-preferences.md) accepts a narrow
reviewed-learning target: explicit feedback on matching manual invocations may
propose a Goal/version-local preference for an existing `public-browser-check`
version. The bounded implementation counts the complete matching
manual population before filtering: two distinct native readback-verified
outcomes with current Helpful feedback and no current Harmful feedback can
produce a proposal. Corrections append an exact predecessor-bound decision;
failed, unreviewed, stale, and unresolved members remain visible and cannot
become successful votes. Insufficient evidence returns `no_learning`.
Feedback is enabled only after the current attempt ends. A decision binds the
exact task revision, latest ended attempt ID, and fence; later changes retain
the full history but make the old decision ineffective. The Library labels
stale historical feedback separately, and a new explicit correction requires
the historical tip and a reason. Historical replay cannot restore eligibility;
stale feedback records `feedback_outcome_stale` and `no_learning`.

The Library runs the provider-free `memory.procedure-recommendation.v1`
capability through the existing routine API and durable native job runtime.
Its Inspector declares local read/artifact permissions, zero inference budget,
one attempt, no automatic retry, a maximum 120-second original deadline,
20 manual invocations, 100 feedback events, and 128 KiB of serialized metadata.
Private source proofs have 4 MiB individual and 16 MiB aggregate bounds. An
explicit owned cancellation creates no preference or positive readback.

Preview, acknowledgment, signed canonical-memory adoption, and rollback remain
separate explicit actions. Future selection rechecks the complete current
population and exact original owner/Root, Goal, reviewed version, package, and
source bindings; another matching invocation or correction makes an old
preference unavailable. Selection loads reviewed version metadata only and
never authorizes or starts invocation or scheduling. Rollback retains the
outcomes, corrections, proposal, and signed memory history.

Preview and adopted Library suggestions both display the exact included list
and count, explain that scheduled invocations are excluded, and disclose that
the deterministic preference is not a measured quality improvement. The actual
isolated managed journey exercised native parent/fixed-leaf execution, feedback,
insufficient evidence, adoption, read-only selection/reload, Harmful correction,
and rollback. Public HTTP responses were intercepted and nonlocal sockets denied;
no model or account contact occurred. These receipts establish the bounded
preference profile; availability requires the installed reviewed program revision.
They do not establish measured quality improvement.

The #889 reviewed procedure surface turns verified Work Board outcomes into reusable,
owner-bound procedures. It has exactly three registered templates:

- `public-browser-check`: one `browser.public-task.v1` leaf;
- `watch-and-public-browser`: `guardian.research-watch.v1` followed by
  `browser.public-task.v1`, with a current watch revision and material-change
  gate; and
- `selected-meeting-prep`: one `calendar.meeting-prep.v1` leaf using the
  existing M5 calendar input contract.

Every plan is schema v2, uses the registered step IDs, capability IDs and
versions, verifies native leaf readbacks, and is limited to two steps and 300
seconds. A preview records the selected task, attempt, job, artifact digest,
readback, owner/session, goal revision, typed input reference and digest. The
browser input needed for later execution is copied into the immutable
server-owned version; routine list/detail responses expose only safe provenance
and digests, never the copied input body.

Preparation creates an exact routine parent, immutable version, install job,
and owner/session-bound approval. The install approval expires after five
minutes. Installation remains blocked until the server confirms that exact
approval as current and approved. A pending approval routes the operator to
the existing Pending approvals review surface; missing, expired, denied, or
stale approval metadata asks for a fresh preview/rebind. A consumed approval
keeps its exact receipt addressable for reconciliation. Package preview,
operator review, activation approval and package activation remain explicit
controls. Activating the package does not activate the procedure: the Library
requires a separate **Activate procedure** action and a current server
readback before enabling invocation or scheduling. A paused procedure uses
**Resume procedure** under the same current package and version checks.
Unconfirmed activation requires an authority refresh before another lifecycle
mutation. Pause, revoke and selected-version rollback remain explicit controls.
No arbitrary approval ID or automatic activation is accepted.

Invocation is manual and requires a fresh active goal revision, current
owner/session authority, current grants and budgets, exact template
parameters, and a new task/input artifact. Public and watch procedures can
also create a finite governed schedule; meeting preparation remains a manual
selected-event invocation. A schedule is bounded by the seven-day procedure
limit and the earlier reviewed goal-budget expiry, uses the existing governed
schedule controls, and can be paused, resumed, or revoked explicitly. Quiet
hours, proactive consent, finite period, outstanding-job, attempt, runtime,
and notification budgets remain admission fences; a quiet-hours or budget
refusal is visible as deferred or blocked work rather than a hidden retry.
Each occurrence also checks its pinned procedure revision, version, plan and
current package lifecycle before publishing a task. A paused, revoked or
changed procedure requires explicit review; the scheduler does not silently
rebind its accepted schedule to newer authority.

All routine, approval, invocation, schedule, and recovery state is bound to
the authenticated owner session. Changing owner/session clears the old
selection and metadata state, and late responses cannot populate the new
session. Unknown or ambiguous mutations retain their bounded exact key and
body for explicit reconciliation/retry; they are never replayed automatically.
Definitive pre-effect rejection can ask for a fresh preview. Native leaf
readbacks are required before parent success, and every terminal result carries
an explicit `no_learning` outcome. Failed, blocked, revoked, expired, and
unknown cleanup states remain operator-visible and retain their recovery
boundary.
Calendar steps recheck the current procedure parent before each provider or
model boundary. Parent cancellation, lease reclaim, expiry and package
revocation cannot be replaced by a child's stored lineage fields.

The v2 procedure surface is designed for the CPU-host contract. The cockpit,
canonical state, artifact metadata, and fixed browser/calendar controls remain
usable when optional local model, GPU, VLM, connector, or provider services are
absent. Governed model work, where the selected meeting path requires it, still
uses the active OpenRouter admission, consent, and budget checks; this branch
has not performed a live provider or account canary.

This remains **Partial** within the declared execution and provider-proof limits.
On October 1, 2026,
the managed CPU-host journey prepared, reviewed, installed and activated a
public-browser procedure, then executed its native leaf and verified both the
parent and leaf readbacks. The leaf artifact hash matched the stored file.
Twelve native vertical tests additionally exercised actual SQLite, Chromium,
package files and intercepted Calendar/model boundaries. These are mechanical
execution receipts; Calendar account/model usefulness and production readiness
remain **external-unverified**. Fresh independent reviews accepted preparation recovery,
interface authority/recovery and the dispatcher compatibility corrections.
After the managed backend restart, a new public-browser invocation completed
with parent and leaf readbacks, a matching artifact hash and explicit
`no_learning`. A separate live response-loss check retained the lifecycle
recovery gate across reload, blocked fresh preparation, and cleared it only
after an explicit exact authority refresh before resume. The implementation
has independent preparation, interface-authority, and dispatcher recovery
validation.

### Governed repository repair (M4 #887) {#governed-repository-repair-m4-887-branch-local-target}

Bounded iterative repository work is **Partial** under
[ADR-030](./decisions/030-bounded-iterative-repository-work.md). An accepted
`repository_work` Task runs up to three manually approved patch iterations within
its original limits: calls, iterations, the 900-second limit and the cutoff.
Since #1284 ([ADR-037](./decisions/037-no-local-cost-limits.md)) there is no
original-cost or iteration dollar limit and no `cost_exhausted` stop; the shared
group limit keeps its call and time parts, and a stored `max_cost_usd` is
ignored. The plan can be literal or a reviewed planner proposal. Each
iteration returns a local patch and the actual pytest or npm output. A check that
exits non-zero feeds the next iteration, and base drift or a dirty tree blocks
execution. One original holds the workspace repository lane, and other repository
Tasks get `repository_execution_busy`. A timed-out, truncated or interrupted check
is a partial: Stop closes it and releases the lane. An expired original closes by
its deadline on Stop, on the next repository admission or on the dispatcher tick.
Only a lost producer or Unknown result stays held. Crash recovery under
[ADR-032](./decisions/032-repository-crash-recovery-evidence.md) remains **Planned**
([#1063](https://github.com/seraph-quest/seraph/issues/1063)), and
`POST /api/workflows/repo-repair/{id}/source-recovery` returns 503. Ordinary repair
behavior below is unchanged.

Checks run as `local_host_execution`. Where the host supports it
([#1065](https://github.com/seraph-quest/seraph/issues/1065)), every repository
git/test/build command runs in a bubblewrap OS sandbox: a fresh network
namespace with only loopback, a cleared environment, no nested user
namespaces, readable but read-only `/usr`, `/etc` and the exact runtime files
(the executables plus only their `lib`/npm trees, never a whole `$HOME` or
`~/.local`; a runtime that would need one reports `runtime_root_unsafe`), a
private size-bounded `/tmp`, only the job's stage directories visible (never
`~/.ssh` or Seraph's database, vault key or other workspace files),
RLIMIT_CPU/AS/FSIZE applied outside and RLIMIT_NPROC inside the new user
namespace. These are per-process limits: address space and file size are
bounded per process and per file, not total memory or total disk use. The
bound runtime paths are listed in the posture (`isolation_runtime_roots`) and
bound into its digest. Every process the tests start ends with the sandbox's
pid namespace, so "cleanup proven" then includes detached processes. Preflight
probes this inside a real sandbox and records the posture
`isolation_claim=bwrap_userns`, `network_isolation=netns_loopback_only_verified`,
`resource_enforcement=rlimit_cpu_as_fsize_nproc_and_wall_timeout`,
`host_access=snapshot_bind_only`; the supervisor re-probes and must match
before running anything. Plain `unshare` is not used because Ubuntu's AppArmor
user-namespace restriction denies it, while the distro bubblewrap profile is
allowed.

When the host cannot provide this (no `bwrap`, user namespaces denied, or a
failed probe), nothing falls back silently: the posture keeps the previous
`isolation_claim=none`/`network_isolation=not_verified` values plus
`isolation_variant=not_isolated` and an `isolation_unavailable_reason`, the
patch approval begins `NOT ISOLATED (<reason>):`, and the tests can use the
network and read the Seraph user's files. The posture digest is bound into the
approval, so a change between variants invalidates earlier approvals. Setting
`require_isolation` (repository sandbox settings, default off) refuses to run
instead. Diagnostics redaction is pattern-based either way.
Approved patches may contain only text sections on allowed paths, and an
iterative publication must equal the base plus the approved input patch.

The #912 bounded profile adds explicit `repo-node24-npm-v1` execution behind
this same Work/API/durable-job journey. [ADR-007](decisions/007-bounded-node-repair-supervision.md)
owns its accepted contract; availability requires the installed reviewed program revision.
[Optional Node Repository Repair](./optional-node-repair.md) describes installed
runtime selection, finite selectors, exact approval and unknown recovery. Settings select
an already installed absolute Node 24 executable. Only finite inspected `npm
test`, `npm run build`, or `npm run build test` selections are accepted; Seraph
maps their script bodies to direct Node argv and never runs npm, shell bodies,
installation or lifecycle hooks. An inspected TypeScript `tsc --project` build
uses copied existing compiler dependencies. Package/lock/config/script/source,
dependency manifests and trusted toolchain hashes bind approval and readback.
Dependencies have separate 512-file/16MiB-per-file bounds inside the shared
64MiB snapshot aggregate; source, patch and output bounds remain explicit.

Native Node supervision is an optional Linux x86_64 capability, verified with
pidfds and a dedicated per-job subreaper. Other platforms or missing facilities
block this selected profile visibly; they do not block Seraph's Python/core
startup or select a fallback. Approval shows exact build/test argv and requires
fresh `local_host_execution`. The Inspector labels preparation evidence as the
recorded job preflight; it does not replace fresh approval/claim checks.
This is host-user execution with no OS isolation
or enforced CPU, memory and PID ceiling. Detached descendants must be reaped
before success. Supervisor death, missing/reused restart identity or exhausted
cleanup/readback deadline remain `unknown_external_effect` and retain the
physical slot until durable evidence resolves them. Model transport in local
acceptance tests is intercepted at the governed boundary; no live provider or
paid-inference proof is claimed.

The M4 capability adds a bounded repository-repair path to the existing Work Board
execution boundary. In **Work → New task → Fix code in a repository**, an authenticated operator
selects an owned active Goal and current revision, then supplies the strict
repository-relative source and focused-test input. The form rejects protected
paths, unsafe references, out-of-scope tests, and unbounded values before the
server creates the typed owner/session-bound input artifact. Seraph then
publishes a `Todo` task with the artifact ID; the artifact reservation and task
publication use separate idempotency keys, and the task carries no caller-
supplied typed reference or raw source path authority.

The pending repair draft is private to the authenticated owner/session. An
unknown artifact or task response retains the exact original keys and payload;
the operator must reconcile or retry that exact request before another
mutation is allowed. Artifact reads expose only safe identity, digest, expiry,
and lifecycle metadata. The server then inspects a private snapshot, pauses
for explicit code-egress consent (its source preview shows the model and what
the provider can read, and the consent must name that model; a model changed
since the preview is refused, #1195), and asks the governed `repository_repair`
route (#1111; `strategist_agent` before) for one strict patch proposal. The operator reviews the exact proposal
and approval target before the selected executor's staged test/readback path
can run.

The repair path binds the source packet, model request and response, patch,
approval, owner/session, Goal, attempt, and durable job by digest. It exposes
blocked, stale, revoked, and unknown recovery states and records
`memory_status=no_learning`. Tests run against the bounded staged snapshot and
do not claim to modify the original checkout. Source text, prompts, model
responses, and credentials stay out of generic operator projections.

The selected repair executor is server-owned settings, visible in Settings →
Repository sandbox and in the Work inspector. A fresh settings document selects
the disabled **Trusted local staged runner** by default. Local execution uses a
private staged directory and fixed test argv as the host user; it has no OS
isolation guarantee, does not claim CPU, memory, PID, network, or filesystem
confinement, and requires a separate exact `local_host_execution` approval for
each job. The approval surface says **Approve local tests on this host** and
shows the host-user filesystem, network, and resource boundary. Settings
selection is never execution permission.

The optional **Docker rootless** profile requires a strict Linux rootless
daemon, pinned image, and independently verified fixed limits. The optional
**Docker rootful** profile uses an existing configured daemon and must
independently verify its non-root worker, network, read-only, capability, image,
and resource posture. Missing or drifted evidence blocks the selected profile;
Seraph does not silently switch between local, rootless, and rootful execution.
The legacy
`engineering.repo-change.v1` path remains strict rootless-only and is shown as a
separate preflight.

The settings and repair status APIs expose a complete typed `executor_posture`
display projection alongside the exact server receipt in
`executor_posture_raw`; `executor_posture_digest_basis=executor_posture_raw`
documents that the unchanged `executor_posture_digest` binds the raw receipt,
not display-only defaults. A blocked Docker receipt therefore reports
`unverified` isolation, network, and resource labels without turning them into
execution authority, while local `host_access` remains visible as the explicit
per-job approval boundary.

On a first managed local start, a newly created workspace is private (`0700`),
settings descendants repaired on the current-owner write path are private,
and the persisted selector file is `0600`. A pre-existing broad workspace or
foreign-owned, symlinked, or otherwise untrusted settings path remains
blocked. Use a private workspace beneath trusted ancestors and retry; Seraph
does not automatically chmod an existing workspace root or shared ancestor.
Saving selectors never starts Docker or changes host resource limits. A legacy
settings document without an executor selector remains rootless-only until the
operator explicitly selects another backend.

The bounded tested-publication profile implements the accepted
[tested repair publication](./decisions/009-tested-repository-publication.md)
and [GitHub connection consent](./decisions/011-finite-github-connection-consent.md)
targets. Its selected `repo-python-pytest-publication-v1` profile reports the
recorded successful preflight from `ok=true`; a `ready` label alone cannot
establish that proof. Preparation does not approve local host execution, and
display normalization does not change the raw authority receipt or digest.
The copied Python environment and fixed Git producer claim no OS isolation.

Publication requires a separate exact preview and approval after the repair's
verified test readback. GitHub settings separately ask for unchecked consent
to named actions on the selected repository, credential and current login,
with a finite expiry. Stopping writes preserves an uncertain job's reservation.
An explicit current-revision readback acknowledgment permits only destination
GETs; it does not replay writes or revive the original approval. A changed Goal
can retain a positive observation while the original task remains Unknown.

The separate unchecked capacity-close control uses complete positive
destination proof and the original producer's verified quiescence to release
only the exact connection reservation. It preserves Unknown effects, costs
and the explicit `no_learning` outcome, and permanently fences the old job
against new writes. Reload discovers owned history without automatic consent,
publication, reconciliation or closure. An ambiguously answered close request
retains its exact body and key; only the server's consistent canonical
inspection can identify an applied receipt or permit explicit discard of a
permanently rejected request. These bounded capability contracts require the
installed reviewed program revision and do not establish live GitHub/provider usefulness.

This remains **Partial**. Intercepted model transport and executor
mechanics prove request, authority, recovery, and readback contracts only. A
local technical preflight can make preparation ready, but execution remains
blocked until the exact per-job host approval is recorded. If Docker CPU,
memory, pids, network, image, or daemon posture cannot be verified, the
selected Docker path blocks without falling back. No live provider/account
canary, paid inference, kernel resource-enforcement receipt, or
original-repository write is claimed. Repair execution uses one durable
`repo-repair-execution` slot across Goals and recovery, releases the
`remote-inference` claim before approval or test dispatch, and sets one
absolute execution deadline for staging, process startup/wait, output drain,
cleanup, readback, and publication; it does not reset that deadline per phase.
Cancellation or unproven cleanup/readback/publication remains blocked or
unknown and is reconciled against the same job/attempt rather than replayed as
a fresh proposal or execution. The final native verifier covers one local API
journey, two approved Goals sharing one physical native worker, same-job API
cancellation with fresh reconciliation, staged subprocess/filesystem
readback, unchanged source/.git state, verified cleanup, and `no_learning`.
Its deterministic model transport is intercepted. Local execution intentionally
has no OS confinement. Provider/account usefulness, live OpenRouter quality,
and Docker resource enforcement remain **external-unverified**. The original
repository is not claimed changed,
and this capability remains Partial within those explicit proof limits.

### Project issues and pull requests (C4.3 #1017) {#project-issues-and-pull-requests-1017}

Project follow-through is **Partial**. It uses the existing GitHub connection and
adds no new write authority. The [GitHub activity source](#github-activity-evidence-1264) is separate:
it is read-only and uses the operator's local `gh` login, not this connection's
vault credential. Routes live under
`/api/capabilities/github/project-source`:

- `GET` returns the sync status and the connection's actual limitations: selected
  repository only, a bounded read window, polling only, unverified token scope,
  bodies truncated at 6000 bytes, and no comments or reviews read. It also names
  a missing credential, a disabled connection or reconcile-only mode.
- `POST /sync` (`ProjectSourceScope`) reads the selected repository only, by
  default 50 items over 3 pages. It stores an immutable snapshot whose items each
  carry a revision (`updated_at`) and a content digest over the title, body,
  state and labels. Comment activity moves the revision but not the digest.
  Another repository is refused. Lost access blocks the read and keeps earlier
  snapshots and local artifacts.
- `POST /findings` (`ProjectFinding`) turns one snapshot item into an inert
  Triage task. The item is quoted as untrusted data between a fence derived
  from the item digest and request key; any `<<<`/`>>>` run in the source is
  split, so the source cannot end the quote. It gives no authority.
  Planning egress needs an explicit acknowledgement, and the snapshot is
  checked for drift first.
- `POST /watch-view` writes a snapshot as workspace text under `project-watch/`.
  An ordinary `workspace_text` source watch on that file produces its own
  reviewed decision packet and verified dossier.
- `POST /responses` prepares a `blocker` or `review_request` comment on the exact
  issue or PR through the existing GitHub follow-through `prepare`. The caller
  names only the watch `packet_id`; the goal and dossier are the packet's own.
  The packet must be verified, owned by this session, and come from a watch on
  this repository's view whose observed text is exactly the referenced
  snapshot's view (`project_response_packet_not_bound` otherwise). The item is
  re-read first, and a changed revision stops with
  `project_source_changed_decision_required`. The comment waits for its own
  approval and is never posted here.
- `GET /lineage/{task_id}` reads the chain from each owner: the source revision,
  the task, the repository roots and each iteration's patch digest, and only
  this task's publications (those of its own repair roots) with approval state,
  the approved and tested patch digests, the bound source revision and the
  verified PR. An unreadable unrelated root is counted, never fatal.

When an accepted change task's repair is published, the preview binds
`project_source` (the task-bound and accepted digests). The item is read again
at prepare, when the approval resumes (outside the configuration lock), and
immediately before the first GitHub write. A changed or closed item stops the
publication before any write (`awaiting_approval` at resume, `blocked` before
the first write) and keeps the completed repair. The operator can accept
the new revision with `acknowledged_project_source_digest` on a fresh prepare,
and that needs a fresh approval. A connection pointing at another repository
refuses with `project_source_repository_changed`. A moved base or a changed
patch is refused by the existing Source and publication checks. An unknown
publication outcome uses the existing readback reconcile and never a second PR.

### Reviewed public evidence pipelines (#914) {#reviewed-public-evidence-pipelines-914-branch-local-target}

The existing task inspector offers a reviewed, fixed chain from
`browser.public-task.v1` to `work.evidence-dossier.v1` and
`work.local-evidence-report.v1`. Its non-executable operation metadata lives on
the existing Work Board proposal. Each leaf uses the existing task, priority,
claim, cancellation and durable job paths. The two CPU leaves use deterministic
local transformations with no model, network, credential access, subprocess or
learning. Public extracts remain quoted structured data, and the verified
report is served as `text/plain` and rendered literally in the cockpit.

Preview an unattempted public browser task and approve the exact source scope
and plan digest. After a producer completes, explicitly materialize its
independently verified next input. Each producer must have canonical native
identity, a settled matching artifact/readback and actual unchanged output
bytes; browser output also needs its typed context-cleanup receipt. The chain
has one absolute deadline of at most 300 seconds from first admission,
further narrowed by the current Goal grant, two attempts per leaf and six
aggregate attempts, 180 seconds per browser leaf and 30 seconds per CPU leaf.
Outputs are bounded to 64 KiB and quoted consumer inputs to 40 KiB.

Goal or source-permission changes durably freeze unfinished claims. Source
replacement requires exact operation and task revisions plus verified
quiescence. It preserves the original deadline, attempt counters, completed
outputs, unresolved liabilities and immutable old handoffs. An unattempted
consumer retains its task identity while only its current link and current
handoff binding change. A completed consumer requires a distinct operation.
A freshly reviewed finite operation may reuse only exact independently
verified completed output for unfinished consumers in the same original
workspace and owner scope, under the current consumer Goal and source policy.
Original attempts, effects and liabilities remain with their original operation.

Materialization reserves its exact operation/version/producer-attempt/consumer
key before writing private bounded files. Interrupted writes resume only that
binding. Reload recovery retains and rereads a bounded exact mutation request
in owner/session-scoped session storage before POST; corruption or unavailable
storage blocks actions, and an uncertain outcome exposes explicit exact retry.

This capability remains **Partial**. The October 3 managed CPU-host receipt
used real operator authentication, actual public HTTPS body extraction, native
browser execution, both deterministic CPU leaves, durable consumed inputs and
verified report readback under the original deadline. This establishes that
finite chain; broader DAGs, model planning, publication and PDF/CSV export are
outside its contract. [ADR-010](./decisions/010-reviewed-artifact-pipelines.md)
owns the accepted target.

### Finite evidence research (#901)

The Work Board offers a finite research dossier form and a focused task
inspector. Select a current Goal, one or two perspective instructions, and at
most four explicit public HTTPS text sources or independently verified
completed Board artifacts. Source acknowledgement is separate from the
existing governed model-egress consent, capability proof and accounting gates.
Each perspective has one synthesis contact; the parent makes no model call.
The original parent deadline is at most 300 seconds, further narrowed by the
Goal, and recovery cannot renew deadlines, attempts or call counts.

Explicit recovery reserves a current phase on the same original Board attempt.
It can continue the persisted source-ready, prompt-ready or funded queue, or
adopt an exact reserved physical child output whose request finished, priced or
not priced yet, without another provider POST. A current Running worker without that completed-output
proof remains blocked from recovery. A request still in flight blocks recovery;
a finished request the provider has not priced yet does not (#1295). After a restart,
startup recovery closes a child whose answered request has a broker receipt as
succeeded, priced or not, and leaves an answered unpriced request record as it
is. Only a job kind whose one inference call is the whole job (a research child,
for example) closes this way, and only when its ledger holds exactly that one
settled call. A job that makes several calls can crash between calls, so its
first receipt proves nothing about the rest (#1302): Goal discovery is left
running by the sweep and held by its programme owner, native repository repair
roots are protected and skipped, and any other job, such as a historical
ordinary repository root, is left blocked (`stale_lease_requires_reconciliation`)
for the operator to reconcile, then retry or cancel; nothing resumes it
automatically; only a request with no recorded answer becomes a lost outcome. Contacted work
without verified output retains Unknown cost and effects; it is never blindly
retried. Generic retry
and unblock cannot create a replacement attempt for an admitted research task.

Cancellation first fences the original operation. It closes only verified
lease-free waits or actual owned workers whose awaited completion is recorded.
An expired lease or an empty process registry does not prove quiescence.
Completed child outputs and actual charges remain visible. Uncertain
source or provider work remains Unknown, and missing proof keeps cancellation
pending. A succeeded child whose request is not priced yet is finished and does
not make the cancellation uncertain (#1295). An answered unpriced request whose
child did not succeed (for example, its output failed verification) still makes
that child `unknown_external_effect`: cancellation cannot tell its outcome from
the request record alone. The inspector offers exact retained-request retry and explicit cost
recovery guidance. Corrupt or unavailable owner/session-scoped session storage
blocks mutations; the full retained request is bounded to 16 KiB.

The dossier is served as verified `text/plain` and rendered literally.
Citation checks establish matching supplied spans and digests, not semantic
truth. Every result records `no_learning`. This capability remains **Partial**
within its declared source and provider-proof limits. The October 3
managed CPU-host journey used actual operator authentication, governed settings
and capability admission, public HTTPS source reads, two native child jobs,
settled accounting, durable input consumption and physical dossier readback.
Its exact retained creation request survived a lost response and browser reload;
the completed dossier rendered literal injection text without executing it.
Only the provider HTTP boundary was intercepted. This verifies the local
runtime and operator journey; it does not establish live provider quality or
actual upstream billing. Independent review corrections require the exact
original child group and current authority before presenting recovery, keep
generic retry/unblock fenced, and preserve one inspector per selected task.
[ADR-012](./decisions/012-finite-durable-readonly-research.md) owns the accepted
target. Local source/output and current policy metadata reads inside selected
SQLite writers are bounded by their contracts; their lock duration and physical
filesystem race limits remain relevant.

### Quarantined downloads and selected desktop drafts (#1014)

[ADR-034](./decisions/034-selected-desktop-draft-actions.md) owns this target.
`POST /api/browser/downloads` takes a request key and at most two exact public
HTTPS file URLs (port 443), plus the exact redirect targets allowed for them.
A JavaScript-free isolated Chromium context reaches each URL in the shared
browser lane. The bytes come from Seraph's own pinned, bounded transport
(public addresses, 10 MiB) and are identified from their content: PDF, DOCX,
XLSX, CSV or plain text. These stop before adoption: a wrong claimed type,
executables, HTML or script-like text, OOXML macros, embedded objects or
external links, an out-of-grant redirect, oversized bytes and the deadline.
Files land read-only in a private quarantine with their source URL, redirect
chain and claimed type. Replaying the same request key returns the recorded
outcome without contacting the site again. `GET /api/browser/downloads/{artifact_id}`
shows metadata and an inert preview marked untrusted; `DELETE` revokes the file.
Seraph never opens or runs a download. Uploads, file choosers and file controls
stay refused before any page event or network transfer. Authenticated-session
downloads wait for #1013.

Desktop drafts run in the local daemon only. Commands:
`python daemon/desktop_drafts.py probe`, `inspect`, and
`replace --replacement-file FILE [--countdown 5]`.

To replace text, run `replace`, focus the target window and select the text
during the countdown. The daemon then shows the exact selected text and
replacement, with control, bidi and zero-width characters escaped and their
byte and code-point counts. Type the shown digest prefix in the same terminal,
then return focus to the target window. The write happens only if the same
window, control, text and selection are back. Afterwards it reads the text
back. Any change aborts with no write. An uncertain write is reported for
inspection and never reapplied.

Allowed controls are plain editable text roles only. A non-exhaustive deny list
refuses terminals, passwords, browsers, password managers, authentication
prompts, payment fields and system settings.

Linux needs `gir1.2-atspi-2.0`, a session bus and accessibility enabled;
otherwise the probe reports unavailable. macOS reports unavailable. The paired
edge status carries the probe; the core never dispatches desktop writes.

### Profiled public form preparation (#1012)

`browser.interact.v2` adds a separate registered HTTPBin public form preview
under [ADR-029](./decisions/029-profiled-browser-interactions.md). The capability
is **Partial**: bounded public-form preparation and preview are available;
authenticated exact transactions (#1013) remain **Planned**. Quarantined public
downloads and selected local desktop draft actions (#1014) are described below.
The existing public browser v1 remains navigate/extract only. From the public
browser Work form, explicitly open the HTTPBin preparation controls, select a
current Goal, acknowledge one public document contact/site access logging, and
open the bounded job. Fill fields using the displayed current opaque nodes,
check/radio controls, and request the literal private preview. Submission stays
blocked; this public echo form does not place an order or mutate a business
object. It imports no credentials, cookies or authenticated session.

The profile pins the reviewed source bytes and exact GET `/forms/post`; any
source drift blocks before Chromium receives the document. Preparation disables
JavaScript, service workers, requests, WebSockets, downloads and popups. Fresh
DOM revisions and original Root/Goal authority are checked before every action.
At most 20 actions and 180 seconds occupy the existing shared browser lane.
Stale or ambiguous nodes stop with a fresh-snapshot requirement. Explicit
**Refresh current page snapshot** captures the original live page, consumes one
bounded action and replaces every opaque node reference. Cached history
inspection does not resolve an uncertain action. Refresh clears private input
and action acknowledgement; continuing requires a new explicit action against
the fresh nodes. At the action bound, only history and cleanup remain available.

Reload uses the read-only owned-job list or exact request-key lookup to inspect
completed/blocked history; it does not reopen a page or renew consent. Private
inputs and preview artifacts are encrypted and excluded from generic journals.
Success requires a current literal preview, private artifact readback and
positive browser cleanup. Closing without a current preview cancels the job.
Admission first requires the existing **Operator ownership and recovery**
control's **Enroll this authenticated scope** action and a live stable operator
identity. Refresh profiles after enrollment. Missing local Playwright files or
a verified native kernel boot UUID report inactive before any child starts.
The canonical physical reservation commits before the same-inode positive
marker is synced and the driver starts. A crash between reservation and marker
keeps unresolved read-only history; inspecting or replaying the request never
launches another browser or infers no-child proof from missing metadata.

Positive physical closure retains the exact lane witness until its cleanup-only
journal receipt commits. A durable CAS conflict keeps capacity reserved.
**Find physical browser cleanup** exposes only original job identity, proof
state and unchanged durable status to the same stable authenticated operator,
including after authenticating through existing ownership recovery. Explicit
acknowledgement records exact physical cleanup; it never adopts output, grants
success, renews old Root/Goal authority, retries an action or resolves an
external outcome. Exact receipt replay cannot clear a later job's reservation.

After lost owner-process cleanup, a changed verified native kernel boot UUID
proves original resources are gone; the same boot stays blocked and requires an
operator-managed reboot if no positive closure witness exists. Linux reads its
kernel boot UUID; Darwin uses the fixed read-only `kern.bootsessionuuid`.
Unavailable native proof or mismatched workspace/inode/job remains blocked.
Process absence, elapsed time and an unlocked file are never cleanup proof.
Every outcome records `no_learning`.

The local Linux Chromium/TCP/SQLite receipts exercise multi-field preparation,
select/check controls, policy denial, DOM drift, private readback and reloaded
history with external sockets/inference denied. These receipts establish those
mechanics; they do not establish a useful business form workflow or production
HTTPBin availability. macOS execution is unverified.

### Bounded public browser tasks

The bounded capability adds `browser.public-task.v1` through the existing Work
Board dispatcher and durable job repository. Its form creates an owner-bound,
immutable input artifact before creating a Todo task; the operator does not
type a workspace path or digest. Artifact metadata reads return identity,
digest, expiry, and lifecycle state, never the input body. Creation and task
binding have separate idempotency keys, and an uncertain response requires
explicit reconciliation or an exact retry rather than an automatic POST.

The grammar permits HTTPS navigation and bounded DOM extraction only. Exact
host and URL-prefix consent narrows the configured global site policy; query
strings are part of that consent. Every request checks all resolved addresses
and connects to a checked global address with the original Host and TLS name.
Redirects require fresh consent and DNS checks. The ephemeral browser disables
JavaScript and service workers and rejects authentication, cookies, popups,
downloads, uploads, forms, and arbitrary scripts. An allowed public GET can
still have site-specific effects; finite consent does not prove universal
absence of mutation.

Each response is limited to 256 KiB. The transport requests identity encoding
and rejects compressed responses before decoding. A site that needs scripts,
authentication, or a compressed response can therefore be unavailable to this
capability even when it works in the operator's ordinary browser.

One browser-task context occupies the cross-process task lane. At most eight
browser tasks can be Ready globally. Each task has at most eight actions,
eight navigations including the initial page, 32 requests, 64 KiB of serialized
output, and 180 seconds, further narrowed by the current goal budget. This
lane uses no model inference and does not acquire the remote-inference lane.
Blocked resource and method callbacks share the 32-receipt progress limit.
Overflow stops further checkpoints and prevents a successful artifact; blocked
resources remain aborted and do not count as dispatched network effects.
Missing browser prerequisites block execution while the CPU cockpit, task
creation, and evidence inspection remain usable.

A blocked durable job still occupies its goal's outstanding-work budget until
it reaches a terminal state. A known admission-budget refusal reports
`goal_budget_outstanding_limit` before browser launch and releases the browser
lane; it does not authorize raising the goal budget or replaying the blocked
job. A malformed or expired deadline before launch records explicit
no-context cleanup. Once launch is entered, unverified cleanup remains unknown.

Execution uses one deadline and reserves time for teardown. Awaited browser
operations use the remaining budget. A stalled operating-system file operation
can outlast this cooperative deadline; late work cannot publish success, and
unverified cleanup holds the browser lane for explicit recovery.

Current task, attempt, goal, session, artifact, and durable lease authority are
rechecked before actions and requests. Success requires expected checks,
artifact readback, and explicit `no_learning`. Cancellation records context
cleanup. Unverified cleanup retains the browser resource and shows
`browser_cleanup_required`; later browser tasks remain unclaimed. Recovery
requires outcome reconciliation and a managed backend restart after checking
cleanup. Restart releases the process-owned resource; it does not authorize
replaying an unknown job. An ambiguous dispatched request or process restart
requires outcome reconciliation and is never blindly replayed. Work Board
status remains separate from the durable execution status; last-known metadata is not a
readiness or success receipt.

Opening a browser result in the existing artifact inspector requests an explicit
owner-bound preview. The backend rereads only the job's canonical result file,
checks its size and digest against the artifact and readback, and returns typed
extracts and checks. The inspector renders the extracted text as plain text.
Routine job and task reads remain metadata-only; a missing or altered result
shows an unavailable preview rather than unchecked file content.

This remains **Partial** and is not Shipped `develop` behavior. Local fixture
execution and production-network evidence are separate proof boundaries;
authenticated browsing and general computer use remain outside this capability.

### Bounded calendar meeting preparation

This remains **Partial** and is not Shipped `develop` behavior. Provider-free
tests establish local mechanics; a working Google account and live model
usefulness remain explicitly **external-unverified** without an authorized
canary.

Calendar settings accept an operator-supplied OAuth client and refresh token as
write-only fields stored in the encrypted vault. Explicit verification obtains
a bounded calendar list. Saving setup does not grant event access or model
egress, and reading verified setup metadata does not repeat a provider call.
An interrupted setup retains its original key. Retries during the 30-second
preparation window preserve the pending result; a later retry reconciles stale
vault material without storing a second credential. Missing material becomes
blocked; unverified cleanup remains visibly blocked for reconciliation.
Event consent binds the authenticated owner/session, an active goal, one
verified calendar, selected fields, a finite window, an event limit, and expiry.
Remote preparation requires an explicit model-egress choice.

Work offers a meeting-preparation form using verified calendars and redacted
events. Selecting an event creates an immutable typed input and a Todo task;
the existing task controls govern admission and execution. The dispatcher checks
the connection, consent, model permission and selected event before it spends an
attempt, and blocks the card if any of them changed or the saved selection
expired. Preparation rereads
the selected event, synthesizes one bounded brief through the governed
strategist route, and rereads the event again. Changed or revoked authority
blocks publication. Completion requires artifact readback and an explicit
`no_learning` receipt. Work shows the actual route and outcome.

An optional finite schedule observes the consented calendar without making a
model call. It creates preparation tasks in Triage for operator review; none runs
until the operator moves it to Todo, and a proposal an earlier version left in
Todo returns to Triage. It coalesces missed
slots, and deduplicates unchanged event revisions. Pause and revoke are explicit
controls. The current schedule lasts at most 24 hours, with earlier consent,
goal, or input expiry tightening that limit. The form shows the effective bound;
requests beyond it are refused rather than failing later without explanation.
An uncertain previous read holds the observation lane until server
reconciliation; an expired lease alone cannot free it. A refreshed list has its
own read digest, while an unchanged event retains the selection provenance
pinned by its existing task.

Settings shows the latest scan outcome separately from the schedule's state.
The server can settle a failed scan as blocked after proving that its actual
read transport has closed, without claiming that the scan succeeded. This
cleanup can finish after consent or session revocation; another scan still
requires current authority. A failed close or a crash without settlement proof
keeps the lane quarantined. Calendar read cleanup cannot settle model charges
or replay the old scan.
Cancellation finishes the scheduler run receipt while preserving any unknown
occurrence. Revocation during proposal publication prevents a new task and
tombstones its unbound input; uncertain artifact cleanup requires recovery.

Unknown request outcomes retain their exact key and body. Closing and reopening
Settings preserves credential-free controls only for the same authenticated
owner/session. Setup credentials stay in component memory and are cleared on
unmount or authentication failure. A deliberate new attempt requires a
confirmed stale refusal or a reconciled known result; refreshing metadata alone
cannot authorize duplicate work.

The existing artifact inspector renders a verified brief as plain text.
Missing, altered, revoked, or expired evidence leaves metadata and recovery
visible without exposing an unchecked brief. Routine metadata reads do not
load provider event bodies or brief content. This capability does not modify
calendar events, send communications, or learn preferences from meeting content.

### Bounded Gmail source, watch, and reply drafting (M7 #890) {#bounded-gmail-source-watch-and-reply-drafting-m7-890-branch-local-target}

The bounded profile adds an owner- and session-bound Gmail readonly path with encrypted
credentials, explicit source and model consent, opaque local message bindings,
bounded metadata watches, and private reply drafts. A watch uses the existing
governed scheduler with the exact `hourly` or `6h` cadence shape, starts in
`not_started`, and may create at most three neutral inbox notices during the
finite Goal notification period. The 512-key seen cursor fails closed with
`coverage_blocked` rather than forgetting older messages. Inbox acceptance is
the explicit human-triage step; scanning never creates an executable reply or
contacts a model per message.

Reply drafting reads the selected message twice around one governed
OpenRouter inference admission. The reviewed source is passed in full up to
8 KiB, model output is exactly `{subject, body, caveats}`, and the server
attaches the message revision before writing a 0600 encrypted private draft.
The private artifact has durable checkpoint, hash, readback, exact-key replay,
and unknown-recovery states. Generic Work Board, inbox, notifications, and
browser storage do not expose the private body or operator intent. The bounded
reply intent is a local 0600 typed-input artifact and remains a plaintext
residual within the local-workspace trust boundary; the source body and draft
remain encrypted private artifacts. Lost setup, reply, and watch responses can
be resolved by their original opaque key under the current authenticated
owner/session. Watch notices obey the Goal's finite quiet-hours and
notification allowance across the whole period; uncertain or over-capacity
coverage stays visibly blocked for reconciliation.

This remains **Partial**. Focused SQLite and intercepted-transport tests prove the bounded
mechanics; CPU-only/keyless OpenRouter operation, a real Google account, live
Gmail usefulness, send operation, and paid model canary remain
**external-unverified**. See the M7 mail wire contract in issue #890 for the
exact request, recovery, privacy, and readback boundaries.

### Scoped connected-source synchronization

Scoped Gmail and Calendar synchronization is **Planned** until reviewed
integration. Its bounded Python contract extends the existing connection,
finite source-consent, vault, canonical durable-job and private-artifact owners.
It introduces no second queue, credential-fetch surface, store or bridge.
New sync admission requires explicit enrollment through the existing operator
ownership flow (`POST /api/auth/ownership/enroll`). An unenrolled or revoked
identity returns `source_sync_operator_continuity_required` before creating a
job or contacting a provider. Native sync uses a fixed Linux boot/PID/start/namespace
witness or Darwin boot-session UUID and native PID/start-time witness. Unsupported
ABI or unavailable lifetime evidence returns `connection_sync_platform_unsupported`
before admission. Darwin parser and recovery fixtures run on Linux; native macOS
execution remains unverified. Existing source read-consents remain unchanged.

The existing Mail and Calendar connection routes own `POST /sync` and
`GET /sync`. `ConnectionSyncInput` contains only `goal_ref`, `connection_ref`,
`source_scope`, `window` and `max_items`. A request carries its own opaque
`request_uuid`. Metadata synchronization requires an explicit
`acknowledge_sync_metadata` grant; upgraded legacy consents retain a zero sync
limit. The bound is a seven-day fixed window, at most fifty metadata records
per provider/run and three pages. Gmail remains selected-label and optional
selected-thread scoped. Calendar uses at most three exact selected calendar
grants. A seven-day Calendar grant requires the explicit sync acknowledgement;
existing narrower grants are preserved. Separate private-item acknowledgement
selects at most ten bodies/details, with Gmail's existing ten-item body grant
unchanged. No sync operation admits inference, send or reschedule work.

Each connection has one fixed provider/scope digest. Changing it requires an
explicit cursor reset after the old reservation has been released through normal
completion or verified physical-only cleanup. Old unresolved effects remain
visible and unchanged. Before vault/provider contact, a serialized reservation mirrors
the existing claimed durable root; every contact, adoption and private read
revalidates the original owner/session, goal, connection, consent and vaulted
credential binding. The reservation grants no authority independently of the
canonical root's lease, fence and deadline. Provider contacts have a two-second
maximum timeout clamped to that original deadline; metadata concurrency is two
and the entire operation remains bounded by 120 seconds and original consent
expiry. Fifty is an upper cap, never a completeness guarantee.

`ConnectionCursor` contains exactly `connection_id`, `revision`, `scope_digest`,
`provider_cursor` and `last_complete_at`. The cursor and provider token remain
in an encrypted private page artifact; the connection row contains only its
canonical job/page pointer, CAS revision, scope digest and active-job reference.
Only complete page adoption with an artifact hash and durable readback advances
that pointer. Interrupted pages retain the last complete cursor and an explicit
unknown root. Exact replay cannot repeat an uncertain contact. OAuth refresh
POSTs and source GETs remain uncertain in the original effect ledger. Explicit
physical cleanup can release only the connection slot after positive original
callback quiescence or verified original process death; it does not settle the
Unknown job, adopt output, decrypt a page, advance the cursor or retry work.
Elapsed lease time is never proof of physical closure. A single rate-limit response
may schedule one thirty-second cooldown under the same root/grant/deadline;
another rate limit or an interruption stays visible for recovery. Restart does
not replay an unknown contact or clear its reservation by age. Physical-only
cleanup validates the authenticated stable operator identity and exact original
root/session/attempt/fence/reservation while preserving all Goal and output
fences. A changed or revoked Goal never authorizes private readback or output
adoption; old Unknown roots remain separately visible after a slot is released.
The fixed cleanup states are running, Unknown, cost liability, failed and succeeded.
An absent effect remains absent. Succeeded cleanup requires the final adopted
job/page/cursor revision, exact checkpoint artifact hash and successful readback,
and a settled ledger; cleanup never reads or adopts the private artifact.
A fresh Goal and explicit new source grant with acknowledged scope reset can
rebind a current versioned item. The new citation invalidates old task evidence
while original jobs, page artifacts, grants and effects remain immutable audit.

Generic citations are `SourceItemRef` values: provider, opaque local identity,
revision, content digest, privacy and expiry. Public discovery, API status and
browser persistence receive no provider token, body or calendar private detail.
`GET /sync` exposes coverage, freshness, the current root/revision, safe failure
and cooldown metadata, and the exact redacted metadata selection for reload.
Private readback requires a separate acknowledged owner API read and the original
grant must still be current. Revocation blocks sync/readback while retaining
audit. Explicit provider deletions become tombstones; list omission alone does
not prove deletion. The typed `collect_connected_source_items` callable reads
exact current citations for the current native Mail reply and Calendar meeting
preparation tasks without granting model egress. Each task can deliberately
select at most three connections and ten unique item references, then separately
acknowledge their use. The task Goal ID/revision must match every original sync
page. Current grants, connection/item revisions, content digest and expiry are
checked before the first primary provider/model contact and before final
adoption, including a metadata-only check in the canonical terminal writer.
The related reader adds no provider contacts; cached private source bytes and
references never enter the primary model prompt. Only classified related
references, coverage and freshness enter the existing result (encrypted Mail
draft; Calendar metadata). Missing lifecycle binding or stale/revoked authority
blocks execution without a source-provider fallback. Empty selections preserve
legacy input and authority digests. These paths record explicit `no_learning`. The app's owned
shutdown stops Cordis and profiled browser sessions while the current task
service and its registry remain owned, then releases that task owner before
stopping the Goal programme and source runtime. This order also covers startup
cancellation and preceding stop failures; the scheduler stops once in the outer
cleanup. It clears only the exact source dispatcher pointer before ordinary
DB shutdown; optional host failures do not replace source authority.

Isolated regression/security checks use disposable SQLite/workspaces, a local
paginated HTTP source fixture, separate-process reservation contention,
encrypted artifact readback and negative authority/schema/migration cases.
They establish these mechanics only. Real Google accounts, production operation
and model usefulness remain external-unverified; no inference or eval is part
of implementation or acceptance.

### Exact owned-calendar reschedule

[ADR-019](./decisions/019-exact-calendar-reschedule.md) accepts one literal
owned-event reschedule through separate exact owned-event/calendar-list identity
profiles, current owner/source proof, one approved conditional PATCH and strict
independent readback. Response loss remains Unknown with no resend; a separate
same-original-Root readonly observation preserves original liabilities. This
branch implementation is **Partial**: actual authenticated SQLite/Vault/native
jobs, approval, encrypted artifacts and managed operator UI have been exercised
with only external Google HTTP/DNS simulated. Live Google remains
**external-unverified**; availability of the bounded profile requires the
installed reviewed program revision.

In Settings, import separate exact read and write profiles. In Calendar meeting
preparation, readonly event selection may leave model consent unchecked;
preparation and scheduled observation still require their explicit model grant.
Select the returned event, verify the exact profile pair, and confirm the three
unchecked finite reschedule permissions. Enter RFC3339 seconds with a literal
UTC offset and an explicit IANA timezone. Create the native task and preview,
approve its exact content, then execute once. Requested `sendUpdates=none` does
not promise that Google reminders or other provider behavior cannot send messages.

The owned task detail exposes the separate Calendar native job. Its local
Root/task-scoped identifiers are discovery hints: canonical metadata must match
the selected task before private content or controls become available. Metadata
remains inspectable after the original Goal closes, while private preview access
uses current permission checks. For an original Unknown with proved transport
closure, choose a new reviewed finite recovery Goal and explicitly acknowledge
four readonly contacts through the exact original read profile. The auxiliary
observation appears separately and never changes the original Unknown, deadline,
authority or write liability. Neither response loss nor reopening automatically
resends a write or observation. Expired active reschedule permission must be
explicitly revoked locally before a fresh grant; expiry never renews permission.
All reschedule and recovery results explicitly use no model and no learning.

Reschedule profile revocation invalidates local authority before credential
cleanup. Owner-scoped Vault deletion and verified unavailable readback happen
outside the native SQLite writer. An interrupted or failed cleanup appears as
`blocked_cleanup`, which permits no provider contacts or private preview reads.
Settings refreshes that metadata and offers an explicit bounded local retry of
the original revoke UUID/digest with the current profile revision. Cleanup never
renews profile authority or changes original native execution history. A verified
unavailable credential is logical cleanup; encrypted audit bytes may remain and
physical erasure is not claimed.

### Exact Gmail reply send

**Partial:** The [ADR-016](./decisions/016-exact-gmail-reply-send.md) operator
path imports two separate grants in Settings → Accounts → Mail → Details: readonly + identity and
send + identity. Importing credentials grants no provider contact. Choose a
current finite Goal and explicitly verify both grants against the same mailbox.
Every refresh requires the exact observed scopes and the same stable identity;
legacy Mail source access remains separate.

Open a completed private Mail draft in the Work Board inspector. Load the local
reply profiles, explicitly authorize a source/identity read, and prepare the
private preview. It shows the verified sender, one recipient, original Subject,
literal saved body and expiry. Local copy edits are not sent. Approve these
exact bytes separately, then send once. The original native operation has a
120-second deadline, one attempt and at most 14 contacts across preview and
execution. Strict independent readback proves the sender's Sent-mailbox state;
recipient delivery is not proven. Attachments, HTML, aliases and automatic
learning are excluded.

An uncertain send remains **Unknown; no resend**. Inspect the original receipt
manually after response loss or reload. Cancellation waits for actual owned
transport closure and cannot erase a possibly accepted send. With the original
live operator session, explicitly select a separate current finite readonly
RecoveryGoal and authorize one Sent observation (at most nine contacts). Its
auxiliary job and bounded observation history can confirm Sent state while the
original status, deadline, Goal, approval, write effect and liability remain
unchanged. A revoked/replaced operator Root, unproven worker closure, incomplete
or ambiguous search, or unavailable private artifact blocks this path. A new
Root cannot adopt the old send authority.

Readonly recovery requires the original worker's versioned transport-closure
receipt, bound to that send's intent, execution fence and complete contact
history. Every new contact invalidates prior-phase closure in its reservation
transaction. A response-lost reservation can qualify when its actual HTTP client
has positively closed; an expired lease, generic restart recovery or an empty
process registry cannot establish closure. Older receipts without this proof
remain blocked for recovery; the app does not reconstruct or resend them.

Focused acceptance uses actual authenticated SQLite, encrypted Vault/private
artifacts, canonical draft admission/accounting, approval, native send and
readonly recovery. Only external Google HTTP is intercepted for send/recovery;
draft preparation separately intercepts the governed OpenRouter HTTP setup
route and records real usage/effective-route receipts. The managed UI verifies
literal multiline rendering, separate approval, sender Sent readback, an
accepted-response-loss Unknown send, separate readonly observation and manual
reload inspection. These receipts establish bounded implementation behavior,
not live Gmail usefulness. Provider search indexing, changes between source read and send,
and human review of untrusted incoming Reply-To remain explicit limitations.

### Reviewed source-change follow-up

Goals expose their success criterion, finite proactive budget, quiet hours, and
review boundary. Source watches offer hourly, six-hourly, or daily cadence and
retain per-run approval by default. A verified material change appears in the
Inbox under **Decisions** with local evidence, freshness, expiry, and recovery
state. Accepting it creates one goal-linked **Triage** task in the existing Work
Board; it does not execute that task or grant additional permissions. Snooze and
dismiss persist without learning. Zero notification allowance keeps the inbox
usable without sending a message.

The Goal loop also offers a separately reviewed public opportunity assessment
policy over selected current public HTTPS watches. It stays disabled until the
operator confirms its finite limits. New verified material packets may produce
a literal cited judgment in the same Inbox; weak judgments remain silent history
and invalid or stale evidence remains blocked. Goal edits require explicit watch
and policy review. Accept creates a Triage review task, and cancel reports actual
quiescence while retaining Unknown inference liability. These judgments do not
execute a capability or update memory. Notifications remain a separate opt-in.
Current cited opportunities offer `Generate read-only plan` for the fixed public
browser-check and public-evidence-report blueprints. Generation makes one
governed request and stages a non-executable Triage card; a separately
acknowledged automatic-staging policy may stage it after assessment. Neither
accepts the plan. Work shows the exact typed preview before explicit acceptance,
then existing native approval and queue rules govern the browser read and, for
reports, automatic CPU dossier/report steps. These retain verified local
readback and `no_learning`. Two contacted generations per Goal per UTC day are
the fixed cap; blocked generation creates no new task or reservation.

Reload performs no Generate or Accept. The canonical Work proposal read may
adopt an already verified original native result without another contact while
the original authority and deadline remain current. Contacted Unknown retains
its cost liability and cannot resend. `Request durable cancellation` waits for
verified transport/context cleanup; a normal same-workspace restart preserves
the original proposal, Root and costs without renewing permission.

Explicit opportunity feedback is now separate from delivery and plan success.
Use **Helpful** only for a completed matching verified plan, or **Not helpful**
for an unwanted opportunity. **Recommend opportunity preference** runs one
provider-free private CPU attempt; zero or insufficient eligible votes returns
`no_learning`. Two verified Helpful outcomes may recommend display ordering;
two Not helpful judgments on one watch may recommend optional suppression.
Review the literal memory preview and separately check its acknowledgment before
adoption. Rollback restores ordinary suggestions without renewing permissions.
Source-watch reads, security/recovery notices and historical feedback remain
available. Preference memory cannot enter ordinary model retrieval. Current
Root, Goal, source, native outcome and complete feedback population are rechecked
at adoption and use; unjudged new work does not become a vote. These reversible
local mechanics do not establish measured usefulness or live provider quality.

New packets replace claimed work only while it has no
provider contact marker, and the existing execution owner must prove closure.
An unowned older execution leaves the latest candidate visibly waiting until
closure or its finite deadline. Input privacy checks include literal source
identifiers and URLs; excluded input blocks assessment while retaining the
verified source-watch result.

See [Guardian Intelligence](./05-guardian-intelligence.md#reviewed-goals-and-the-source-change-inbox)
for ownership, readback, idempotency, and bounded recovery contracts. Independent
review corrections for current authority, original output integrity, automatic
staging proof, canonical Work detail and cancellation cleanup were accepted.
Local source execution and live external/provider usefulness have separate evidence
boundaries; live external/provider usefulness remains **external-unverified**.
This capability remains **Partial**.

## Models And Runtime

Ordinary inference follows the accepted #775 OpenRouter route; ADR-025 permits
only the separate optional NEAR text capability described above. The UI and
`/api/runtime/status` report the effective gateway,
model, verified-or-unknown upstream, consent, budget, and degraded state; a
configured key or model is not proof of a live route. Model-fabric settings,
canaries, proof, receipt, and runtime-path status surfaces are explicit
operator controls. Their local deterministic and intercepted-transport checks
do not require a provider key or network call; a live canary remains an
operator-authorised optional check.

The pre-#775 GPU topology (a direct GPU text endpoint and a VLM wrapper,
configured through `LOCAL_LLM_API_BASE` and `SERAPH_VLM_*`) is retired by
ADR-040: those variables are ignored and create no route. The operator's own
server, chosen per slot in Settings → Model, replaces it. `/api/settings/model-fabric` reports
configured profiles and policies. The `model_fabric` field in
`/api/runtime/status` reports
selected and attempted routes, the last actual successful route, fallback,
degradation, receipt persistence, and fresh/stale/missing capability proof.
Settings retains last-known metadata if a refresh fails and labels it `STALE`.

Capability canaries are intended to run only from an explicit authenticated operator action through
`POST /api/settings/model-fabric/canary`. Each canary targets one exact profile,
capability, endpoint/model/adapter binding with a bounded deadline and no
fallback. Status and settings reads never launch inference.

**Identity dependency:** the fabric does not synthesize operator identity.
REST/WebSocket chat remains fail-closed with zero model transport when ingress
has not bound an authenticated principal. The completed model-fabric and
authenticated-ingress milestones preserve that boundary; governed inference
does not weaken identity checks.

Named profiles such as `codex-openai` and `claude-anthropic` are API model-route
names only. They do not invoke Codex CLI, Claude Code, or another external agent
runtime. Seraph owns planning, capabilities, tools, approvals, and receipts.

## Screen Awareness And Reports

**Shipped foundation:** the observer can ingest permitted context, store screen
artifacts, route screenshot analysis through the governed OpenRouter vision
adapter when cloud consent and capability configuration are present, and feed
report infrastructure. Capture, analysis, and report synthesis are separate
stages and expose separate failures.

**Daemon capture handoff (ADR-035, #1147, Partial):** the native daemon makes
no cloud model call; its OpenRouter OCR provider is removed and Apple Vision
OCR stays on-device as the daemon's only OCR provider (the cloud-backed
`codex-local` provider was removed by operator decision on 2026-11-13; a
`codex-local` setting falls back to Apple Vision and the CLI refuses it). When screen analysis is enabled and this
Mac is paired, the daemon uploads each allowed capture to the validated loopback
or Tailscale Serve HTTPS (`https://<node>.<tailnet>.ts.net`,
[#1600](https://github.com/seraph-quest/seraph/issues/1600)) backend
at `POST /api/observer/captures`, authenticated with the scoped paired-edge
credential and its stored pairing policy (not a browser cookie; the daemon
sends no Origin). The backend rejects built-in blocklisted apps, non-PNG/JPEG
bytes, captures over 8 MiB or 50 MP and bursts over 30 per minute,
stores the image privately (0700/0600, atomic rename) under the screenshot
folder's `.seraph-daemon-captures/`, and creates the observation through the
folder ingest/dedupe path with the real app name, window title and capture
time, queued for the governed vision job. The daemon's bounded local
analysis (Apple Vision text; any other `local_analysis.provider` is rejected
with 422) becomes the
observation's summary/activity/project and digest content until governed
analysis exists. A repeated `capture_id` is idempotent. These files are not backed up
([#1141](https://github.com/seraph-quest/seraph/issues/1141)).

**Stored screenshot limits ([#1263](https://github.com/seraph-quest/seraph/issues/1263), Partial):**
`archive_max_mb` and `archive_retention_days` (screen-analysis settings) are
enforced. A capture is stored once: when the backend stored the upload
(accepted, duplicate or suppressed) the daemon writes no archive copy; it
archives under `--capture-archive-dir` only when the backend did not store it
(unpaired, failed, blocked, over 8 MiB) and `preserve_captures` is on. A
near-duplicate the backend suppressed is kept nowhere. The cap applies **per
store** (MiB, `0` = no size cap), and each store is pruned only by the process
that writes it, oldest first, never following symlinks, bounded per run
(5,000 deletions, 200,000 scanned entries; a cut-short run reports
`over_cap`). The backend prunes `.seraph-daemon-captures/` for size after each
accepted upload, inside the ingest lock, and for age plus size in the daily
`screen_cleanup` job, using the shorter of the observation retention and
`archive_retention_days`; it never touches operator screenshot-folder images
or the daemon archive. The daemon prunes its archive (whole captures, PNG plus
sidecars, only files it names) for size after each archive write, for age plus
size when the limits received from the backend change, and at UTC day
rollover. It deletes only under limits received from the backend in that
process, nothing before the first successful settings fetch, and keeps the
last received limits through a backend outage; its last result is in
`daemon-status.json` as `capture_budget.archive_prune`. The daemon reads the limits from `GET /api/settings/screen-analysis` with its paired-edge headers when paired (in both local loopback and authenticated Tailscale HTTPS modes, [#1600](https://github.com/seraph-quest/seraph/issues/1600)); without a pairing in authenticated mode that read returns 401 and the
daemon keeps its fallback/last received limits without pruning its local archive. A 200 that
lacks either limit, or a backend whose `screen-analysis-settings.json` is
unreadable (the GET then omits both limits), also leaves the last received
limits in force; the backend skips its own pruning with `settings_unreadable`
and reports `capture_store.limits_status`. While the file is unreadable,
`PUT /api/settings/screen-analysis` and the folder picker return 409
`settings_unreadable` unless the PUT carries both `archive_retention_days` and
`archive_max_mb`; `POST .../disable` always succeeds but stores only
`enabled: false` and `limits_unknown: true`, which every reader treats as
unreadable until both limits are saved (#1266). A non-zero `archive_max_mb` below 8
(one capture can be 8 MiB) is refused with 422, and the file a request just
wrote is never pruned by that request. The settings file is written atomically.
`PUT /api/settings/screen-analysis` no longer accepts the legacy capture fields
`preserve_captures`, `archive_dir`, `min_seconds_between_captures` and
`max_daily_captures` (422, [#664](https://github.com/seraph-quest/seraph/issues/664)):
Seraph reads local image files and does not own capture cadence. An existing
settings file that holds them still loads; the GET projects them read-only for
the optional daemon and lists them in `deprecated_compatibility_fields`. After a topology
switch or a long run of failed uploads, the two stores together can hold up
to twice the cap until retention ages the idle store out. A record whose
image was pruned stays readable: `GET /api/observer/screen-artifacts` reports
`artifacts.image_available: false`, `/analysis` returns 200 with the stored
metadata and `image_available: false` (a legacy row whose sidecar is gone
returns `analysis_available: false`), `/image` and `/provider-output` return
404, and a capture pruned before its governed analysis ran becomes
`source_missing` and leaves digests and reports. `GET
/api/settings/artifact-storage` reports `screenshot_folder.capture_store`
(bytes, file count, cap, retention), shown read-only in the cockpit as
"Stored captures". Existing archive files are removed only by these rules, and
by `delete_after_analysis` (default on, configurable in **Settings → Automation →
Screenshot folder** as **Remove screenshots after analysis**, #1599), which
unlinks non-symlink image files inside the screenshot folder after semantic
analysis succeeds (and deletes suppressed duplicate copies during folder scans)
while retaining failed/blocked images and leaving stored `ScreenObservation`
analysis, digests, and end-of-day reports intact.

**Daemon context post ([#1248](https://github.com/seraph-quest/seraph/issues/1248), [#1600](https://github.com/seraph-quest/seraph/issues/1600), Partial):**
the daemon's window-context post `POST /api/observer/context` uses the same
native ingress as the capture upload (loopback or authenticated Tailscale Serve HTTPS `https://*.ts.net` from a tailnet peer IP; plain HTTP or non-tailnet peers are refused with `daemon_edge_transport_denied`). A request with neither an Origin nor a
cookie skips the Origin requirement (the host allow-list still applies, and
in local no-login mode so does the loopback-peer rule), gets no operator
session, and must present the paired-edge
credential (`Authorization: Bearer` plus `X-Seraph-Node-Device` /
`-Pairing` / `-Extension` / `-Reference`). The handler verifies it with the
capture upload's check (active pairing, matching identity, policy allowing
`media.ingest` / `screen_capture`) before reading the body, which is bounded
to 1 MiB; a missing, invalid or revoked credential is refused. A request that
carries an Origin keeps the browser origin and operator-session path
unchanged, and a cookie without an Origin is still refused with
`mutation_origin_required`. An unpaired daemon still posts without the
credential, is refused, logs once that context posting needs pairing and keeps
capturing locally (if screen capture is enabled); a paired daemon logs a refused context post once per state
change, and `last_context_post_at` in daemon status records only accepted
posts.

**Daemon notification receipts ([#1258](https://github.com/seraph-quest/seraph/issues/1258), [#1600](https://github.com/seraph-quest/seraph/issues/1600), Partial):**
the daemon's poll `GET /api/observer/notifications/next` and receipts `POST /api/observer/notifications/{id}/ack`, `/fail`
and `/display-attempted` were refused with `mutation_origin_required`, because
the daemon sends no Origin. A request to exactly one of those routes
with neither an Origin nor a cookie, over loopback or Tailscale Serve HTTPS (`https://*.ts.net` from a tailnet peer IP in password-auth mode), skips the Origin/cookie requirement (host allow-list still applies, and local no-login mode remains strictly loopback-only). The middleware authenticates the paired-edge credential and resolves
its live owner operator (`authenticate_principal`), so the claim and receipt stay fenced to the owning principal, and notification handlers additionally check the paired-edge credential before reading the body (bounded to 4 KiB). A
missing, invalid or revoked credential is refused, and the
`X-Seraph-Daemon-Id` header must still match the receipt's `worker_id`. No
other notification route (dismiss, dismiss-all, test, reconcile) gains a
no-Origin pass. A paired daemon sends its paired-edge headers on these routes
only to its validated loopback or Tailscale HTTPS backend; an unpaired daemon's receipts are
still refused.

The optional [selected-text companion](https://github.com/seraph-quest/seraph/issues/926)
implements ADR-022's ordinary top-frame Chromium text profile within
[ADR-008](./decisions/008-portable-core-and-consented-context.md). A deliberate
gesture, offline preview with deletion-only redaction, current paired Task/Goal
permission and exact native approval precede encrypted private attachment.
Current-owner reads and tombstone-first discard remain separate from historical
execution success. Attachments bypass screenshot observation, model analysis,
learning and generic model ingestion. Linux companion receipts do not establish
macOS execution or native desktop capture; missing adapters block capture while
the portable core remains usable. Pairing alone grants neither execution nor
data egress, and protected-surface checks cannot identify every sensitive page.
Availability follows the reviewed installed revision described above.

### GitHub activity evidence for the end-of-day report (#1264) {#github-activity-evidence-1264}

**Partial ([#1264](https://github.com/seraph-quest/seraph/issues/1264)).**
Seraph can collect the operator's own GitHub activity for a day, store it as
evidence, and use it in the end-of-day report (see **In the end-of-day report**
below). Code: `backend/src/integrations/github_cli.py` (the only code that
starts `gh`), `backend/src/integrations/github_activity.py` and
`backend/src/scheduler/jobs/end_of_day_goal_report.py`.

- **Credential.** It uses the operator's local `gh` login. `gh` holds the
  account's full GitHub access and Seraph cannot narrow it. Seraph never reads
  the token: it does not run `gh auth`, and it does not open `gh`'s config,
  hosts file or keychain. It only sends the GET requests listed in the panel
  (`/user`, `/users/{login}/events`, `/repos/{repo}`, `/repos/{repo}/issues`,
  `/repos/{repo}/commits`, `/repos/{repo}/pulls/{n}/commits`). The cockpit and
  the effective-grants rows always say: "Uses the operator's local gh login
  (full gh scope; Seraph only issues read GETs)." See the
  [ADR-011 addendum](./decisions/011-finite-github-connection-consent.md#addendum-local-gh-login-as-an-activity-read-source-1264).
- **Turning it on.** Run `gh auth login` yourself, in your own terminal. Then
  open Settings → Accounts → GitHub → Details → **GitHub activity for reports** and press **Check
  gh login**. Seraph runs `gh --version` and `GET /user` and shows the version,
  path and login; it stores nothing. Choose the repositories, tick the
  acknowledgement (optionally the model-analysis box) and press **Enable**. The
  server reads `/user` again and refuses (409) if the account differs from the
  one shown. **Collect now** collects today (in `USER_TIMEZONE`) and lists the
  stored items.
- **Turning it off.** **Switch off** in the panel, or revoke the
  `github_activity` row in effective grants. After that no code path starts
  `gh`. Stored items stay for audit. If `gh` is later logged in as a
  different account, the next run stops the source (`gh_login_changed`) and it
  stays off until you enable it again. Being logged out, `gh` missing or no
  network only fail that run; the source resumes when the same account is back.
  The source belongs to your ownership identity, not to one login. Any live
  login of that identity sees it, its items and its effective-grants row, and
  can switch it off; each switch-off writes an audit event
  (`github_activity` / `source_revoke`) naming the login that did it, and the
  response says whether that event was recorded (`audit_recorded`). A new
  login, an explicit logout or a login's idle or
  absolute expiry does not stop it and does not need re-enabling. Nothing
  expires by time. What changes it:
  - **Revoke ownership** sets the row to `stopped`, reason
    `owner_identity_revoked`, in the same transaction as the revocation. An
    identity revoked any other way leaves the row `active`, and each run then
    ends `blocked` / `owner_identity_revoked` before starting `gh`.
  - A workspace restore or rollback sets it to `stopped`, reason
    `workspace_restored`; the restore and rollback receipts count it
    (`github_activity_sources_stopped`).
  - For a source enabled in local no-login mode, resetting that root or
    switching the mode off leaves the row `active`, and each run ends
    `blocked` / `local_root_retired` before starting `gh`.
  - A stop from a login of another ownership identity sets it to `stopped`,
    reason `stopped_by_another_identity` (see the next point).

  Switching off cannot recall a request already in flight: one read-only GET
  may still reach GitHub just after you switch off, and its result is
  discarded.
- **A lost ownership identity (#1270).** A password login without the
  continuity cookie or a recovery code has no ownership identity, and the
  panel says so: if you enabled the source before, recover that ownership
  first (log in with your recovery code, or from the browser that holds the
  continuity cookie). Enrolling a new identity instead leaves the earlier
  source with the old identity, where it keeps collecting. So every
  authenticated login of the workspace, with or without an identity, sees the
  sources of other identities in the panel and as
  `github_activity_other_identity` rows in effective grants, and can stop an
  active one (**Stop that source**, or revoke that row;
  `POST /other-identity-sources/{id}/stop` with its revision). That view
  carries only the source id, its state and revision, a fixed message and
  the stop control (the effective-grants row: the owner marker, the credential
  kind and the fixed sentence): never the GitHub login, the `gh` path, the
  scope, the stopped reason, timestamps or the items. Active sources are
  listed first, so a bounded list cannot hide one. Stopping only removes
  authority. Enabling again, collecting and reading items stay with the
  owning identity. Each stop writes an audit event (`github_activity` /
  `source_stop`) naming the login that stopped it; the response's
  `audit_recorded` says whether it was written. A password login needs an ownership identity before it can
  enable a source of its own.
- **Where it works.** Only where the backend runs directly on your computer as
  you (`./manage.sh -e dev local ...`) with `gh` installed. `gh` is looked for
  only at `/opt/homebrew/bin/gh`, `/usr/local/bin/gh`, `/usr/bin/gh`,
  `/home/linuxbrew/.linuxbrew/bin/gh`, or one absolute path you type, never
  through `PATH`. The path must end in `gh` and must not be inside Seraph's
  workspace or process runtime directory. The binary must be owned by you or
  root and not group- or world-writable; its directory must be owned by you or
  root and not world-writable. The resolved binary must stay under the
  install prefix it had when you enabled the source (so `brew upgrade gh`
  keeps working). Each run records the binary's path and SHA-256 and notes
  when it changed; a changed hash does not stop the source. The Docker and
  production compose images have no `gh`, so the panel reports it unavailable;
  mounting host `gh` config into a container is not supported. On Linux a
  keyring login needs `DBUS_SESSION_BUS_ADDRESS` in the backend's environment.
- **The child process.** `gh api --method GET --hostname github.com -i` with a
  fixed endpoint, no shell, `stdin` at `/dev/null`, a new empty private working
  directory, a 30 s per-call liveness bound, 1 MiB stdout and 16 KiB stderr
  (stderr is dropped). The environment is built from nothing: `HOME` from the
  passwd database, `PATH=/usr/bin:/bin`, prompts and update checks off.
  `GH_TOKEN`, `GITHUB_TOKEN`, `GH_HOST`, `GH_CONFIG_DIR`, `GH_DEBUG`, proxy, CA
  and loader variables from Seraph's environment (including `.env.dev`) are
  never passed. Proxy variables are deliberately not passed, so an operator
  behind a mandatory proxy sees `gh_request_failed`.
- **What counts.** The account `GET /user` returns, pinned by numeric id.
  Commits whose GitHub author or committer is that account (on the default
  branch, up to 3 branches you pushed that day, and your own pull requests
  updated that day); your own pull requests opened, merged or closed; your own
  issues opened or closed. Branch names are percent-encoded; a branch name Git
  would refuse is skipped and named in the run's limitations. Reviews and comments are not collected yet. A commit
  whose e-mail is not linked to the account cannot be attributed and is noted.
- **Scope.** Default: repositories named by your own GitHub events that day.
  You can always read listed repositories, limit discovery to owners, and
  exclude repositories. GitHub's event feed can lag by minutes to hours and
  covers only 30 days, so listing your main repository is recommended; a day
  older than 30 days with no listed repository ends partial.
- **The day.** `[local midnight, next local midnight)` in `USER_TIMEZONE`,
  converted to UTC; DST days are 23 or 25 hours. Items store only the UTC
  instant, and the day is derived when read. Collection for today stops at now.
- **Storage.** `github_activity_sources` (the opt-in, keyed to the operator
  identity; no token column),
  `github_activity_runs` (one row per run with status, reason, limitations,
  counts, call count and the binary) and `github_activity_items` (repository,
  kind, number or sha, title, a URL Seraph builds itself, UTC time, and the
  run that first and last saw it). Re-collecting a day updates rows in place.
  Each run writes one audit event (`github_activity` / `gh_cli`) with its run
  id and trigger; a run you start (**Collect now**) also records your login
  (principal and session) as its lineage, while a scheduled run records none.
- **Limits.** One `gh` process at a time, at most 120 per run and 10
  repositories, no retry and no sleep. A rate-limit answer, or a response with
  no remaining quota, ends the run and keeps what was read. The calls count
  against your own `gh` rate limit. A run that was blocked (switched off,
  scope changed, login revoked) stores nothing; items are written only in the
  same transaction that confirms the source is still on at the run's revision.
- **States.** Every run ends `complete`, `partial`, `failed` or `blocked` with
  one fixed sentence, for example "GitHub source blocked: gh is not logged in
  to github.com for this user. Run gh auth login in your terminal." or
  "GitHub source blocked: no gh command is available where Seraph's backend
  runs." A run that started and never finished is reported as such; no state
  deletes earlier items.
- **Routes** (operator session required), under
  `/api/capabilities/github/activity`: `GET` (status; starts nothing),
  `POST /gh/check`, `PUT /source`, `POST /revoke`, `POST /collect`,
  `GET /items?report_date=YYYY-MM-DD`,
  `POST /other-identity-sources/{id}/stop`.
- **In the end-of-day report.** The 21:00 job and the manual report route
  (`POST /api/settings/end-of-day-report/manual`) first run one collection for the report's
  day (trigger `scheduled` or `manual_report`), then build the report from
  stored rows only. A manual run collects only when the requesting login
  belongs to the ownership identity that owns the chosen source, and its
  audit event names that login. From any other login, or a login without an
  identity, the report uses the stored rows, writes a `github_activity` /
  `report_collect` `skipped` audit event, and carries the limitation
  `manual_collection_skipped_not_source_owner`. There is no
  second cron and no wait: collection finishes or records why not, then the
  report reads the store. Neither stage can fail the report.
  - **Which source.** The report is one per workspace. It uses the active
    source; if more than one ownership identity has an active source, it uses
    the most recently enabled one and adds the limitation
    `multiple_active_sources`. With no active source, the most recently
    changed source says what happened (switched off, stopped).
  - **Report keys.** `github_activity` (status, the one sentence, reason code,
    limitations, run id, collected-until, login, `model_context`
    `included`/`not_allowed`/`not_sent`, counts by kind, repositories and up
    to 200 items, each with a `G#` ref and the URL Seraph built) and
    `goal_evidence` (`mapped`, `unparsed`, `not_requested` or `blocked`; per
    goal the cited `G#` refs, whether screen evidence was cited, and
    `rolled_up_from`; `goals_without_evidence`, `github_without_goal` and
    counts of rejected citations). `body` stays the model's text,
    `goal_alignment` stays `[]` and the schema stays
    `seraph.end_of_day_goal_report.v1`. Commits with one title in one
    repository (rebased or squashed work) collapse into one item that carries
    `same_title_count`.
  - **Prompt.** With no source ever enabled the prompt is byte-for-byte what it
    was before. That promise needs the activity tables to be readable: when
    the report cannot read them it cannot tell whether a source exists, so the
    prompt gains a section saying only "GitHub evidence could not be read from
    the local store." and "Do not infer anything about GitHub work from its
    absence." Otherwise a `## GitHub activity` section sits before
    `## Goals`: the source, the collection status and its limitations, a count
    line, and at most 60 lines / 6,000 characters of
    `[G#] repository | kind | #n or short sha | title | local time`, inside a
    fence derived from the run and the items; titles are cut at 120
    characters, control characters removed and `<<<`/`>>>` runs split. No URL
    is sent. Consent is checked first: when the model-analysis box was not
    ticked, the section says only that GitHub evidence exists but was not
    shared, in every state, with no login, `gh` path or status sentence. When
    it was ticked and the day's state is failed, blocked, stopped, switched
    off, not collected or running, the section holds one fixed sentence for
    that status (never the login, the `gh` path, an exit code or another
    account) and "Do not infer anything about GitHub work from its absence."
    The full sentence stays in the report and the cockpit. Titles also lose C0
    and C1 controls, line and paragraph separators and bidi controls. Goals get `[A#]` refs and their
    parent, and the model is asked to start with a `<goal_evidence>` block
    citing only `[G#]` and `SCREEN`.
  - **After the answer.** Code extracts the block, keeps only citations of
    refs it sent (unknown goals and ids are dropped and counted), rolls
    sub-goal evidence up to parent goals through `Goal.parent_id`, and
    computes the goals without evidence and the records tied to no goal. In
    the text every link a reader could follow (any `http(s):`, `ftp:`,
    `javascript:`, `data:`, `vbscript:` or `file:` run, a protocol-relative
    `//host`, `www.`, or any `github.com` or `githubusercontent.com` host such
    as `api.github.com` or `gist.github.com`) becomes `[link removed]`, and a `[G#]` that was not sent becomes
    `[unverified reference]`. With no block the mapping is `unparsed` and the
    text is kept (links still removed). Links exist only in
    `github_activity.items[].url`.
  - **Blocked analysis.** When the model call is skipped or blocked, the
    report still carries `github_activity`, and `goal_evidence` is `blocked`.
  - **Stored episode.** Metadata gains `github_activity_status`,
    `github_activity_item_count`, `github_activity_run_id`,
    `github_activity_reason_code` and `goal_evidence_status`: codes and
    counts only, never the sentence (which can name a login or a `gh` path).
    This metadata is read only by the reports API, not by memory recall or a
    prompt. Items stay in the private report archive and the activity table,
    not in memory content.
  - **E-mail.** Unchanged when no source exists. Otherwise one line, "GitHub
    evidence:" followed by the status sentence and the counts, is added to the plain text and one row to
    the HTML; no titles or links are e-mailed. Resend template variables are
    unchanged.
- **Residual risk.** Anything already running as you can replace `gh` or run
  `gh auth token` itself; the binary checks do not defend against that. The
  argv builder is the only limit on what is sent, so a change to
  `github_cli.py` is a change to an authority boundary.
- **Proof.** Fake `gh` runner and a fake `gh` executable in a temporary
  directory; no test runs the real `gh` or reaches the network. Behaviour with
  a real `gh` login is **external-unverified**: the first live call is the
  operator's own **Check gh login**.

### Permissions in Connections

**Partial.** The Connections section's **Permissions** panel (folded under
[What's connected](#connections-whats-connected-1368) since #1368) lists the current login's grants from
`GET /api/extensions/effective-grants`, each with its revoke control. Every
grant's `limits` is a flat map: a value is null, text, a boolean or a finite
number. The cockpit checks the whole inventory against that rule and shows
"Authority metadata is incomplete" instead of any grant when a value breaks it.

- **NEAR TEE row (#1368).** The `provider_policy:near_tee` row reports one
  entry per configured slot (`slot_text`, `slot_vision`, ...), each `active` or
  the slot's block reason. It used to carry them as a nested `slots` object, so
  once a NEAR TEE slot was configured the cockpit discarded the inventory and
  no grant or revoke control was shown.
- **Owner-side check.** The inventory checks each provider policy row on its
  own: it must be of kind `provider_policy` with a `provider_policy:` grant id,
  and within the same bounds as the cockpit (required text fields, at most
  2048 characters of text, at most 64 limit keys, scalar limits, known
  controls, well-formed related jobs). A row that fails is left out, the
  backend logs a warning naming the row and the failed check, and
  `provider_policy` is listed under `unavailable`; the other rows, such as the
  NEAR TEE egress revoke, and every other grant are still returned. If the
  provider owner itself fails, its exception type is logged and no provider
  row is returned.
- **MCP server rows (#1553).** Each MCP server whose Accounts card manages an
  allow list shows as a `mcp_server` row: the joined tool names
  (`limits.allowed_tools`, bounded to the panel's 2048-character text bound,
  with a count of the tools left off), the exact `allowed_tool_count`, whether
  the server is enabled and connected, and the allow list's persisted revision
  — `0` when never edited, bumped by every edit that changes the stored list,
  stored in the server's JSON config entry so it survives restarts. The row has
  no revoke control: its allow list is edited on the Accounts card. Like the
  provider rows, each MCP row is checked on its own: a row that breaks the
  panel's bounds (a malformed stored revision, a server name too long to show)
  is left out with a logged warning naming the row and the failed check, and
  `mcp_server` is listed under `unavailable`, while the other rows are still
  returned. If the MCP owner itself fails, its exception type is logged and no
  MCP row is returned.
- **Waiting (#1368 follow-up).** The panel sets no time limit on a request:
  a read on a busy host may be slow and still right. While a request is open
  it shows "Loading grants…" (for the first read) and a **Stop waiting**
  button. Stopping, whether the request or its response body was still in
  flight, says so in plain words and changes nothing; after a stopped revoke
  it tells the operator to press **Refresh grants** first, and the retry
  stays disabled until a refresh succeeds.
  When **Stop waiting** goes away while it has focus, focus moves to
  **Refresh grants**; if the operator had moved focus elsewhere, it is left
  alone.
- **Revocable rows only.** A provider policy row offers **Revoke** only when
  its configuration is ready; the owner refuses a revoke otherwise. A row in
  `blocked_configuration` has no control, and the panel says the configuration
  is not ready, so there is nothing active to revoke.

Not established: why the request can take long on a busy host. It was seen
only while the host was heavily loaded by unrelated work.

### Reading stored end-of-day reports

**Partial.** The cockpit **Reports** section (under **More** on narrow
screens) lists the end-of-day goal reports that
the scheduled job already stored, newest first, and shows one selected report.
It is read-only: it cannot generate a report and starts no model call.
The list loads again after a remount (#1368): under React StrictMode, which the
dev server and the managed local stack use, the first request is aborted by
the simulated unmount, and the section used to stay on "Loading stored
reports…".

- `GET /api/reports/end-of-day?limit=1..100` (default 30) lists each report's
  date, timezone, stored time, status, stored `analysis_provider` label, goal
  counts and tracked minutes.
- `GET /api/reports/end-of-day/{episode_id}` adds the stored body, the
  activity/project/source mix, switch count and the archive SHA-256 values.
  Unknown ids and episodes that are not end-of-day reports return 404.
- **GitHub evidence (#1264).** List items carry `github_activity_status` and
  `github_activity_item_count`. Detail adds `github_activity` and
  `goal_evidence` from the verified archive, each field re-validated: an
  item URL that is not a GitHub commit, pull request or issue URL is dropped.
  When the archive does not verify, `github_activity` has only the stored
  status, reason code, item count and the fixed sentence for that status
  (`items_available: false`) and
  `goal_evidence` is `null`; reports from before #1264 have `null` for both.
  The cockpit shows a **GitHub evidence** card (the sentence, the fixed
  credential line, the limitations in plain words, such as two ownership
  identities with active sources, counts and items as links), a **Goals and evidence** table,
  and turns a `[G#]` in the body into a link only when a stored item with a
  valid URL carries that ref.
- Only `observer` memory episodes from `end_of_day_goal_report` whose metadata
  has kind `end_of_day_goal_report` and schema
  `seraph.end_of_day_goal_report.v1` are listed. The repository reads at most
  1,000 candidate rows per listing.
- **Blocked reports.** A report whose `analysis_provider` is `blocked:<reason>`
  is shown as **Blocked** with its reason, and its body appears as a blocked
  notice rather than a report. Report generation, storage and email are
  unchanged; the scheduler receipt for such a run is tracked in
  [#1140](https://github.com/seraph-quest/seraph/issues/1140).
- **Mix breakdown.** The mixes come from the report's own JSON archive, used
  only when its path is inside the report archive and its SHA-256 matches the
  stored value. Otherwise the detail falls back to the episode's stored minutes
  and observation count and says the breakdown is unavailable.
- **Privacy.** Responses never include archive or receipt paths, raw screen
  samples or a structured per-app breakdown; the stored report text is returned
  as written and may mention apps. The routes sit under `/api/*`, need the
  operator session and, like the read-only `GET /api/observer/screen-artifacts*`
  routes, answer localhost requests as well as authenticated Tailscale Serve
  HTTPS owner sessions backed by an enrolled, stable operator identity
  (`POST /api/observer/screenshot-folder/scan` and
  `POST /api/observer/screen-artifacts/{observation_id}/reanalyze` remain
  strictly localhost-only).

### Portable selected browser text profile (#926) {#portable-selected-browser-text-926-branch-local-target}

[ADR-022](./decisions/022-portable-selected-text-context.md) accepts one optional
Chromium companion journey: deliberate ordinary top-frame selection, offline
preview and deletion-only redaction, signed metadata, exact original Root/Task/
finite Goal approval, signed matching bytes and encrypted private task readback.
The existing native job owns its immutable capture identity and irreversible
discard tombstone; pairing alone grants no execution or analysis. Text remains
untrusted D1 context with `no_learning` and no automatic model/evidence ingestion.
The companion's absence or unsupported protected surface is visibly blocked and
does not prevent either macOS or Linux from hosting the CPU core. Browser privacy
checks require operator review and cannot guarantee that ordinary prose has no
secrets. This bounded profile is **Partial**, available with the installed
reviewed program revision. Actual Linux Chromium companion receipts establish
the selected browser journey; macOS execution and native desktop capture remain
unverified.

## Memory

### Sourced entity facts (#1313)

**Partial (wiki, knowledge graph, consented extraction endpoint, and daily/weekly rollups shipped; shared-entity 404 disclosure remains).**
A fact is a typed claim about one entity
(`memory_entities`): a predicate from a closed list (`role`, `located_in`,
`works_on`, `member_of`, `prefers`, `committed_to`, `note`) and a value,
optionally naming a second entity. `role` and `located_in` hold one active
value per entity; the others may hold several.

- **Never written silently.** `POST /api/memory/fact-proposals` creates or
  replays a proposal and writes no fact. `POST
  /api/memory/fact-proposals/{id}/review` with `accept` or `reject` must
  quote the revision and `preview_digest` the operator saw. A changed proposal
  is refused with `fact_proposal_changed`. `POST .../revise` stages an edited
  value as the next revision, which the operator then accepts. Accepting
  writes the fact and its source row; rejecting records no learning. Each step
  writes one audit event carrying ids only, never fact text.
- **One review per claim.** A repeat of the same request, or the same claim
  (compared after Unicode, spacing and case normalisation) while it is
  pending, returns the existing proposal, unless the two differ in the fact
  they correct (`fact_claim_pending`), so a correction is never folded away.
  A claim that is already an active fact is refused with
  `fact_claim_already_active`.
- **Corrections.** A new value for a single-valued predicate is refused with
  `fact_conflicts_with_active` unless the proposal names the fact it corrects.
  Accepting a correction marks the old fact `superseded` and links it to the
  new one; nothing is rewritten in place.
- **Sources.** Every fact has source rows (`source_kind`, `source_ref`,
  optional excerpt). All four `FactSourceKind` values are enabled in
  `backend/src/memory/facts.py`: `operator` statements, `conversation_message`,
  `memory`, and `connector_item`. An operator-stated fact's source is the
  operator's own request id, and nothing is copied. Non-operator sources must
  exist, be live (not forgotten, tombstoned, or purged), and belong to the same
  operator identity; their excerpt must be at least 8 characters after
  normalisation and must quote whole words of the canonical source text
  (spacing and case aside): a shorter excerpt, or one found only inside a
  word, is refused with `fact_source_excerpt_invalid`; an excerpt the source
  does not contain at all is refused with `fact_source_excerpt_mismatch`. The
  stored excerpt is the source's own words. Another owner's source, a missing
  one and one without lineage all answer `fact_source_unavailable`. Accepting
  checks the source again.
- **Consented deterministic extraction.** `POST /api/memory/wiki/extract-proposals`
  requires an explicit `consented: true` flag (failing closed with `403
  extraction_consent_required` otherwise) and `source_kind` (`memory` or
  `connector_item`). It reads authoritative owned database records (ignoring
  any caller-supplied `items[].text`), calls
  `extract_facts_from_memory_records` or `extract_facts_from_connector_evidence`,
  and stages `proposed` proposals only (`memory_status: "proposal_only"`),
  never auto-accepting.
- **Deleting a source** removes its evidence in the same transaction (ORM hooks
  for `memory` and `connector_item` sources; raw SQL mutations bypass ORM hooks
  and must call the explicit cascade helper):
  - the source rows citing removed records go;
  - an active fact left with no source is `retracted` (for deleted
    conversations, unless the operator edited its value, in which case the
    operator's review becomes its source); facts that are not active are left
    alone;
  - every proposal citing the removed records loses its excerpt;
  - pending proposals are `withdrawn`, and withdrawn and rejected proposals
    also lose their value: their claim, request-idempotency and preview keys
    become random `removed:` tokens, so no hash of the deleted text survives;
    an accepted-after-edit proposal keeps its claim key, but its pre-edit
    claim key and preview digest are tokenized;
  - a pending correction of a fact retracted here is `withdrawn` too, since
    its target is gone and it could never be accepted;
  - a decided proposal keeps its status and revision, so its review replays.

  Accepted values stay, because the operator reviewed them. One audit event
  records the counts, including withdrawn corrections.
- **Entity Wiki and daily/weekly rollups.** Owner-scoped Markdown Entity Wiki
  pages and the Knowledge Graph render via `GET /api/memory/wiki/entities`,
  `GET /api/memory/wiki/entities/{entity_id}`, and `GET /api/memory/wiki/graph`
  without reading shared `MemoryEntity.canonical_name`. Deterministic daily
  (`YYYY-MM-DD`) and weekly (`YYYY-Www`, ISO week) summary rollups archive to
  `artifacts/entity-wiki/rollups/{owner_hash}/{daily,weekly}/{period_key}.md`
  with `0o700` private dir checks, `dir_fd` + `O_NOFOLLOW`, `0o600` atomic
  rename writes, SHA-256 `content_digest`, idempotent replay, zero inference,
  and zero shared `canonical_name` reads. Scheduled jobs
  `entity_wiki_daily_rollup` and `entity_wiki_weekly_rollup` run with
  `allow_model_inference=False`; operators can list and trigger rollups via
  `GET /api/memory/wiki/rollups` and `POST /api/memory/wiki/rollups/generate`.
- **Reading.** `GET /api/memory/entities/{id}/facts` returns the active facts
  (`include_history=true` adds superseded ones), each with every source, at
  most 50 per page with a `next_cursor`. `GET /api/memory/fact-proposals` is
  paged the same way. The entity table is shared, so the response carries
  only the entity type, and it returns 404 `fact_entity_unavailable` unless
  the reader has a fact or proposal on that entity. Proposing a fact does
  reveal whether a shared entity id exists (an unknown id answers 404); entity
  ids are random, and closing that shared-entity existence disclosure remains
  open. `POST /api/memory/wiki/extract-proposals` shares the same 404
  entity-existence check when one or more candidates are extracted.
- **Ownership and lifetime.** Rows belong to the stable operator identity and
  survive re-login. A session without proven ownership continuity is refused
  with 403 `ownership_proof_required`; a revoked or expired session gets 401
  `authentication_required`, as on the rest of the memory router. Nothing expires and nothing decays; the
  consolidator, embeddings and memory decay do not touch facts.
- The in-session cores mirror the Cordis `memory.propose` and
  `memory.applyReviewed` shapes, so the #1064 memory mutation service can
  route fact reviews through Cordis with the other memory mutations.

### Cockpit shell layout (#1172)

The cockpit shell has one fixed hierarchy. Talking to Seraph, what needs the
operator and honest status stay visible in every section. Rarely used controls
sit one click away. This layout is **Partial**: the defect fixes are covered by
focused component tests. The layout was checked visually only in an offline
preview with redacted fixtures, not in a live managed cockpit.

```text
┌ No login (local only) ── gate strip, shown whenever local no-login mode is on ┐
├ SERAPH / <section> · [N approvals waiting] · [● <chat model> · <summary>] ·    │
│                       [Commands ⌘K] · [Settings] · [⋯ More]                    │
├──────────────┬──────────────────────────────────────┬────────────────────────┤
│ Needs you    │ Section canvas                        │ Conversation dock      │
│  approvals   │  Home · Inbox · Work · Goals ·        │  thread picker         │
│  desktop     │  Library · Connections · Reports      │  "Seraph · <doing now>"│
│  queue       │  (Work/Connections panes flow inline; │  messages              │
│ Sections     │   Goals renders inline)               │  composer              │
└──────────────┴──────────────────────────────────────┴────────────────────────┘
```

- **Conversation.** The dock on the right is the only conversation surface,
  and every section keeps it. It holds the thread picker, **New thread**, the
  current Seraph activity, the messages, onboarding prompts and the composer
  (the collapsed voice-input section was removed by #1179). **Shift+C** opens and focuses it. It can be collapsed to a slim
  **Chat** tab, and the open/closed choice persists. Before this change,
  messages showed only in the optional **Conversation** window. The default
  section view had no visible chat, only a thin composer at the bottom.
- **Talking to Seraph (#1368).** The composer is a multi-line field that grows
  with the text: **Enter** sends, **Shift+Enter** adds a line, and Enter does
  not send while an input method is composing (including Safari's
  composition Enter, reported as key code 229). Seraph's replies render as
  Markdown (headings, lists, tables, code, links); the renderer builds React
  elements only, shows any HTML in a reply as text, and links only `http`,
  `https` and `mailto` targets. Links never nest, show their address on
  hover, and may hold balanced parentheses; bold and strikethrough stay on one
  line. Block quotes, lists and inline marks nest at most 8 levels and deeper
  marks are shown as written; inline parsing is near-linear, and a paragraph
  over 4,000 characters keeps its line breaks without inline marks. If a reply
  still fails to render, it is shown as plain text instead of breaking the
  page. Code blocks and tables can be reached with the keyboard to scroll
  them. The operator's own messages are shown as
  typed. Seraph's unprompted messages are labelled **Seraph**, not by their
  intervention type. An empty thread offers three starter messages; choosing
  one fills the composer and sends nothing. A thread without a title is listed
  by its date and last line. When Seraph is idle the activity line is the
  single line **Seraph is ready** (its explanation stays in the live region for screen readers, and a warning or error is named on the collapsed **Chat** tab); working, waiting, offline and fault states
  keep their label and explanation. This is **Partial**: component tests and
  the offline fixture preview cover it; no live turn was sent.
- **Needs you.** At the top of the navigation rail: pending approvals, from
  `/api/approvals/pending`, open the approvals pane. The shell reads one page of
  8, so a full page shows as **8+**. Queued native desktop
  notifications open Settings → Accounts → Desktop with its Details open, and the card says how many wait. A link leads to Home for next steps,
  Inbox decisions and blocked work. If approvals have not loaded, the rail says
  so ("Approvals not confirmed · check again") instead of showing zero.
- **Narrow windows (#1368).** At 768 px and below the dock sits above the
  section. An open dock keeps its own height (at most 55% of the window; its
  message list shrinks first and the dock scrolls if it still cannot fit), so
  the onboarding banner and composer are never drawn over the section below.
  Only the quiet idle line hides its activity detail there; a warning or
  error keeps its explanation visible and in the live region.
- **Priority editor.** Escape closes the goal editor, like its backdrop and
  close button (#1368). It is ignored while an input method is composing.
  With unsaved edits (including the programme panel's draft brief, days and
  notifications, measured against the last accepted or resumed programme),
  Escape, the backdrop, the close button and **Cancel** all ask first: a
  modal question with **Discard changes** and **Keep editing** (which has
  focus; Tab stays on the two answers, and the rest of the editor is inert).
  Escape again, or **Keep editing**, returns focus to where it was, or to the
  title when that was the backdrop or is gone.
- **Status.** One trigger shows the chat model and an overall summary.
  Its popover lists the live link, chat model, tools and approvals, context
  signals, desktop presence, interruption budget and version. Each item names
  its source endpoint under a closed **Details** fold (#1368). Every state that is not ready says why and links to the
  fix, usually a Settings section such as Model, Native, Policies or General.
  Expected configuration is labelled **No action needed** and never raises the
  summary. One example is the desktop daemon turned off by `DAEMON_ENABLED=false`.
- **Observer context.** `/api/observer/state` reports `data_quality_reason`
  next to `data_quality`. It is a comma-separated list:
  - `unscoped_fallback`: this operator scope has not been refreshed yet.
  - `source_error:<type>`: the source raised or has no runner.
  - `source_degraded:<type>`: the source reported itself degraded.
  - `no_active_sources`: no observer source is enabled, or only goals are and
    the refresh had no scope to read them for.

  Only `unscoped_fallback` is shown as expected: **Not refreshed yet**,
  **No action needed**, and **Partial context** in Seraph presence. A source
  error, a degraded or missing source, or `stale` is a warning that names the
  sources and raises the header summary; Seraph presence shows **Context
  degraded**. A `degraded` value without a reason, as from an older backend,
  is a warning ("reason not reported") and is never called expected.
- **Chat model truth.** The label comes from
  `/api/runtime/status.effective_runtime`, the `chat_agent` path. Top-level
  `provider`/`model` are configured defaults and are never shown as the chat
  model. A receipt retained from an earlier browser session is labelled
  **not confirmed**. A fabric route with no attempts is not reported as
  degraded just because its persistence is `unknown`.
- **Version.** The bundle build is compared with the backend `build_id` from
  live runtime status. A mismatch is a warning with a reload or restart hint. A
  retained earlier receipt is never shown as the backend version.
- **Home first run and empty sections (#1368).** Home opens with "Updated"
  and the snapshot time, and nothing else above the sections; the note that
  opening a row rechecks ownership and permissions is under **About this
  snapshot**. Home stays mounted while another section is shown, and it reads
  its first page again every time it becomes the active section again, not
  only the first time; a later page the operator paged to is kept until
  **Refresh Home** or **Restart Home snapshot**, and a later page never shows
  the calm state. When every one of the six sections is confirmed empty, the load
  succeeded, the snapshot is a single page (no later page and no continuation
  after it) and the shell's **Needs you** rail does not show a pending
  approval, Home shows one state, **Nothing was waiting when Home updated**
  followed by the snapshot time, whose action is **Get your first result**.
  That button reports whether the setup is open (`aria-expanded`), and opening
  the setup moves focus into it. When the rail shows pending approvals that
  the snapshot does not list, the calm state is not shown, the approvals card
  says "The Needs you list shows approvals this snapshot doesn't" with **Open
  approvals**, and Home reads its first page again (a later page is not
  re-read, so an expired continuation never turns into an error); that read is
  triggered by the change in the rail's list, not by a timer. Home moves
  keyboard focus to a row only when asked (a return from an inspector, used
  once and then cleared), never on a background re-read, and never while
  focus is somewhere visible outside Home, such as the chat composer. A degraded, blocked or
  unavailable section is never folded into the calm state: the section cards
  stay, with "Metadata" and the section state, and "absence of rows does not
  confirm empty work". A confirmed-empty section among others is one short
  line: **Nothing waiting at last update** on a single-page snapshot, and
  **Nothing on this page** when the snapshot has other pages, since those may
  hold rows for that section. Home no longer repeats the section rail as a row
  of **Open …** buttons; those appear only when Home could not load at all,
  next to the failure. One onward link stays: a **Programme progress** card
  with rows says that digests and decisions are in the Inbox and offers
  **Open Inbox**. This is **Partial**: component tests and the offline
  fixture preview cover it.
- **Home rows.** Each Home row leads with a human headline, such as the Goal
  or Inbox title, "Review plan" or "Approval waiting". One state line follows,
  with relative times like "2h ago"; the exact instant is on hover. Task,
  attempt and approval identities, ISO source times, ownership and
  historical-method metadata move into a per-row **Details** disclosure. The
  Home snapshot carries no Task titles, so Task rows name the next action
  instead.
- **Onboarding.** While onboarding is active, a one-line banner at the top of
  the dock ("Seraph is asking a few questions to get to know you.") offers
  **Skip onboarding** and can be dismissed. Skip onboarding stays in the More
  menu. The welcome message says in plain words that Seraph will ask a few
  short questions, that until then it can only work on the profile and
  priorities, and that the operator can ask to skip them.
- **More menu.** Holds Start fresh, Skip onboarding (while onboarding is
  active), Priorities overlay, Capability palette, Extension studio, Show or
  hide conversation, and **Workspace windows**. Workspace windows is the
  existing floating pane manager. Its drawer now also holds the
  Default/Focus/Review layouts, Reset view and Save view. Shortcuts appear in
  the menu and in tooltips (Ctrl/⌘+K, Shift+1–3, Shift+C, Shift+Q, Shift+S).
  The four permanent hint chips were removed. The Settings toggle for cockpit
  hints still controls per-window hints.
- **Plain names (#1368).** Headings use everyday words; code identifiers, API
  routes, test ids and persisted pane ids are unchanged. The Inbox heading is
  **Decisions** (was "Guardian decisions") with "Things Seraph noticed that
  need a decision from you."; its list is **Waiting for your decision** (was
  "Guardian intervention inbox"), described without naming one kind of item,
  since it holds source changes, notices and opportunities, with **Selected
  decision** beside it. The Work board window and its board region are
  **Tasks**, with the meta line "your tasks" (was "Work board", "bounded
  operator tasks", "operator execution board"); messages, buttons and labels
  that said "Work Board" now say Tasks or task. Library's memory heading is
  **Memory**, "What Seraph remembers, and where it learned it." (was
  "Canonical memory"), and other visible "canonical memory" wording says
  memory. Connections' grants panel is **Permissions** (was "Effective
  permission grants"); its description says that watching sources, accounts
  or devices, sending data to a model, and changing things outside Seraph
  each need their own permission. The inspector window is **Selected item**
  (was "Operations inspector"), and the Windows menu uses **Tasks** and
  **Selected item** too. The Goals empty loop line reads "Pick a goal to see
  what Seraph is doing about it." In the status popover each source fold is
  named "Details for" and the item's label. Elsewhere in this guide, "Work
  Board" names the subsystem behind **Tasks**.

Root causes of the defects reported in #1172 on `develop` @ 0850178d:

- **Empty canvas on Goals.** `activeSection` persists in local storage. The
  Goals section had no canvas content of its own: it only set the priorities
  overlay's open flag, which is not persisted. After a reload the canvas was
  blank. Goals now renders the same single `QuestPanel` instance inline,
  through a portal. Section surfaces no longer depend on Windows-layout pane
  visibility, so the Focus or Review layouts can no longer blank Work or
  Connections.
- **Stale model and version labels.** The shell fetched runtime status only in
  Work, Connections or the Windows workspace. Other sections kept showing a
  receipt retained in local storage from an earlier configuration, for example
  "LOCAL GEMMA STALE" and build `v2026.4.11`. A bounded shell refresh now runs
  in every section: runtime status, observer state, pending approvals and the
  policy modes every 30 s, plus one continuity check per mount.
- **Red "Degraded" presence.** Seraph presence turned any observer
  `data_quality=degraded` into a red fault, but the frontend could not tell an
  operator scope that has not refreshed yet from a failing source. The backend
  now reports `data_quality_reason`, and only the not-yet-refreshed case is
  shown as expected.
- **Unknown chips.** "Desktop unknown", "bundle unknown", "budget ?",
  "state pending" and the "unknown tools/approval" chips came from data the
  shell had not loaded, shown without a reason. They became status items with
  reasons and actions.
- **Home stuck on "Refreshing…" in the dev server.** Under React StrictMode,
  the Home loader's first request was aborted by the simulated unmount and was
  never re-armed. It now reloads on remount.

### Cockpit type and control floor (#1368)

The cockpit reads in one type system. This is **Partial**: it is a stylesheet
change checked by a stylesheet test and in the offline fixture preview, not in a
live managed cockpit. The component kit below replaces the floor in Settings,
Home and the conversation dock; other sections still rely on the floor.

- **Fonts.** `frontend/src/styles/tokens.css` names two stacks: the operating
  system's UI sans (`--font-ui`, Inter when the machine has it) and its
  monospace (`--font-mono`). Every stylesheet names fonts through these
  tokens. The page loads no font or stylesheet from another origin; the Google
  Fonts link and the Press Start 2P body font are gone. The shell, Settings and
  every modal use the sans stack. Monospace is for ids, hashes, paths and code.
- **Sizes.** The scale is 12, 13, 14, 16 and 20 px (`--text-xs` to
  `--text-xl`). No stylesheet sets text below 12 px, and
  `frontend/src/styles/floor.css` lifts the Tailwind arbitrary sizes
  (`text-[8px]` to `text-[11px]`) that older panels still ask for. It sets
  only the size; line height stays with the utilities and components. A test
  refuses any other size under 12 px in a component and any small size with
  anything attached to the class (a variant such as `sm:`, an arbitrary
  variant such as `[&>p]:`, or the `!` important modifier), which the floor
  would not reach.
- **Controls.** A button, input, select or textarea that a component leaves
  without a class takes the cockpit's border, background and text colour
  instead of the browser default. Any component rule or utility class
  overrides it.
- **Light theme.** Inactive Settings tabs and the local no-login badge in
  Settings → General keep readable contrast.
- **Global pixel rendering** (`image-rendering: pixelated` on every element)
  is removed.

`frontend/styles.readability.test.ts` fails if a stylesheet sets a size under
the floor, names a font outside the tokens, loads a remote font or stylesheet,
or restores global pixel rendering.

### Cockpit component kit (#1368)

Settings, Home and the conversation dock draw their controls from one small
kit in `frontend/src/components/ui/`, so each kind of control looks the same
in all three. This is **Partial**: component tests cover every piece and its
states, and a stylesheet test checks its colours; it was not checked in a live
managed cockpit. Goals' priority list has moved onto it. In Goals, the
priority editor (`GoalForm`), the goal loop panel, the programme panel
(`GoalProgrammePanel`) and the section header's **New goal** button have not
moved yet, nor have Inbox, Work, Library and Reports. Connections' **What's
connected** list is drawn by the kit; the panels folded under it have not moved.

| Piece | What it draws |
| --- | --- |
| `Button` | One button in four variants: **primary** (the one main action, such as **Send** or **Get your first result** on an empty Home), **secondary** (every other action), **quiet** (a lesser action beside a stronger one, and icon-only buttons such as collapse and dismiss) and **danger**. A default and a compact size; disabled buttons are dimmed and do not act. It never submits a form unless it is the form's submit button. `buttonClassName` gives the same look to a button another component draws. |
| `Field` with `Input`, `Select`, `Textarea` | A real `<label>` tied to its control, optional help text and error text. The control reads the help and error as its description and is marked invalid when there is an error. The label can be kept for screen readers only. |
| `Pill`, `ToneDot` | A status word in a tinted pill, and the small coloured dot: good, info (working), warn (needs you), bad (blocked) or off. The word always carries the state; the dot is decorative. |
| `Card` | A framed block with an optional heading and actions. |
| `Checkbox` | A native checkbox in the cockpit accent with a visible focus ring, dimmed when disabled. It has no label of its own; the owner names it. |
| `Fold` | A closed disclosure on `<details>`/`<summary>`, open or closed by its owner or by itself; content can mount on first open. |
| `EmptyState` | A heading, what will appear, one action and an optional quiet line. |
| `LoadState` | Loading, empty, error (with **Try again** when the owner can read again) and ready. It draws the state it is given and never waits on a timer. |

- **Look.** Sans text from the type tokens, nothing under 12 px, square
  hairline frames, and a visible 2 px focus ring. Colours come only from the
  cockpit's own tokens, which the dark and light themes both define;
  `frontend/src/components/ui/ui.css` names no colour of its own. The
  Settings and Goals size overrides no longer reach kit controls.
- **Settings.** The shared pieces in
  `frontend/src/components/settings/settingsLayout.tsx` (`SettingsRow`,
  `AccountCard`, `SettingsDetails`, `SettingsFold`, `SettingsGroup`,
  `cardButton`, `settingsActionClass`, `settingsLinkClass`) are drawn by the
  kit with the same names, props, labels and test ids. Each card's one button
  is a compact secondary button; lesser actions are compact quiet buttons;
  the status dot uses the theme's colours instead of fixed green, yellow and
  red.
- **Home.** Refresh, the paging and onward buttons, and the shortcuts shown
  when Home could not load are kit buttons; each section is a kit card; the
  calm first-run state is a kit empty state whose one action is **Get your
  first result**; a failed or partial read is a kit error line; row details
  and **About this snapshot** are kit folds. Continuation rows stay list rows.
- **Conversation dock.** **New thread**, collapse, the **Chat** tab, starter
  messages, **Review approval** and **Open Settings** in messages, the
  onboarding **Skip onboarding** and dismiss buttons and **Send** are kit
  buttons; the thread picker and the composer are kit fields (the composer
  keeps its "Enter to send · Shift+Enter for a new line" help as its
  description); the activity dots are kit tone dots.
- **Goals (slice 9).** Each priority's status is a real checkbox named
  "Done:" and the priority's title, checked when the priority is completed.
  Ticking or clearing it sends the same status change as the old "[ ]" / "[x]"
  toggle (active to completed and back, with the stored revision), and it is
  disabled for recovered read-only priorities, as before. Paused and abandoned
  priorities show that word beside an unticked box, and the word is the
  checkbox's description for screen readers; ticking one completes it, as
  before. The row actions are compact kit buttons with words: **Inspect**,
  **Edit** and **Delete**, each named with the priority's title for screen
  readers; **Delete** still asks for confirmation first. On phones (below the
  `sm` width) they are always shown on their own line under the title, since a
  touch screen cannot hover. From `sm` up they appear on hover or keyboard
  focus, and a narrow row (deep in the tree) still drops them under the title
  instead of squeezing it. In the priorities modal the list's **+** is now
  **New goal**; the inline Goals section shows only its header's **New goal**.
  Search, level and domain filters are kit fields with screen-reader labels.
  Priority domains list only the domains that hold at least one priority; when
  none does, one line says "No domain has a priority yet." instead of five
  bars at 0%, and the completed count is hidden while there are no
  priorities. The numbers are the dashboard's, unchanged. Goals and Settings
  scope styles, including the Goals section's own field rule in
  `CockpitShell.css`, no longer reach kit controls.
- **Removed.** The unused `PixelBorder` component and its `.pixel-border`
  style.

### Work: one New task menu (#1368)

Work opens on the task board. Its header has one **New task** button and
**Refresh board**, instead of the eleven task buttons it had before. **New
task** opens a menu of the kinds of task you can start; each shows a plain
name and one line about what it does. Choosing one opens the same form its
old button opened, with the same steps. This is **Partial**: backend and
component tests cover it; it was not checked in a live managed cockpit.

| Menu entry | Opens | Was the button |
| --- | --- | --- |
| Describe a task | the typed task form | Describe a task |
| Prepare replies and meeting notes | the communications preparation form | Prepare communications |
| Add a task by hand | the goal-linked task form | Create task |
| Check public web pages | the public browser task form | Public browser task |
| Research a question | the research form | Research dossier |
| Tidy up JSON | the fixed JSON formatter | Isolated JSON formatter |
| Run a tool you added | the reviewed authored package form | Reviewed authored package |
| Compare two invoices | the private invoice comparison | Private invoice comparison |
| Ask a private model | the NEAR text question | NEAR text question |
| Prepare for a meeting | the calendar meeting preparation form | Calendar meeting prep |
| Fix code in a repository | the repository repair form | Repository repair |

- **Where the list comes from.** The menu reads
  `GET /api/work-board/task-types` (operator session required, like the rest
  of `/api/work-board`). The backend projects it read-only from the Work
  Board's capability registry, `REGISTERED_CAPABILITIES` in
  `backend/src/work_board/dispatcher.py`, in
  `backend/src/work_board/task_types.py`: an entry is listed only while the
  capability it creates is registered there as task input. **Run a tool you
  added** uses the authored-package namespace, and **Add a task by hand**
  needs no capability. The endpoint writes nothing, contacts no provider and
  starts no work.
- **Response.** `{"task_types": [{"id", "label", "description",
  "capability_id", "available", "unavailable_reason"}]}`. `id` is a stable
  code the cockpit keys its forms on (`describe`, `communications`,
  `board-task`, `browser`, `research`, `json-format`, `authored-package`,
  `document-compare`, `near-text`, `calendar-prep`, `repo-repair`);
  `capability_id` is the registry's kind code, or `null` for the hand-written
  task and the authored namespace.
- **Can't start now.** An entry whose registration carries a block reason, or
  that needs the typed task planner while it isn't running (**Describe a
  task**, **Prepare replies and meeting notes**), is listed but cannot be
  chosen, and its line says why in plain words. An id this cockpit has no form
  for is shown the same way. Everything else each form checks (goals,
  consent, connections, a configured model) is still checked by the form, as
  before.
- **Keyboard.** The button says it opens a menu and whether it is open.
  Arrow Down or Up opens it on the first or last entry; the arrow keys, Home
  and End move; Enter or Space chooses (Space on release, so the release
  never lands on **New task**); Escape or a press outside closes it, and
  Escape puts focus back on **New task**; Tab closes the menu and moves on
  from **New task**. The menu is drawn over the page next to the button, so
  the short Work panel never cuts it off: it opens toward the side of the
  window with more room, upward when there is little room below, scrolls
  inside itself when long, and follows the button when you scroll or resize. Choosing an entry also leaves
  focus on **New task** while its form opens, and the hand-written task form
  returns focus there when it closes.
- **States.** The list is read when Work opens and again each time the menu
  opens, so availability is current; a list already shown stays on screen
  while it is read again, and stays if that read fails. Before the first list
  arrives the menu says it is loading; if there is no list yet and the read
  fails it says so with **Try again**; if the server offers none it says
  that. These use the kit's `LoadState` and `EmptyState`.

### Connections: what's connected (#1368)

The cockpit's **Connections** section opens on **What's connected**: one row
per account or connection that Seraph's existing status endpoints report. Each
row has the account's name (a calendar or Gmail label, a login, a repository)
and its service, a status pill (**Connected**, **Needs attention**, **Not
connected** or **Couldn't check**), one plain line, and one action, **Open in
Settings**, which opens that account's card in Settings → Accounts. Nothing on
this page changes an account. This is **Partial**: component tests cover the
list and its readers; it was not checked in a live managed cockpit.

| Source | Endpoint | Rows |
| --- | --- | --- |
| Telegram | `GET /api/telegram/status` | One; "Not paired." when there is no pairing |
| Calendar | `GET /api/calendar/connections` | One per saved calendar that isn't disconnected, else one "Not connected." |
| Gmail | `GET /api/capabilities/mail/connections` | One per saved Gmail account that isn't disconnected, else one "Not connected." |
| GitHub | `GET /api/capabilities/github/connection` | One, named by its repository; "Not set up." when nothing is chosen or allowed |
| Forgejo | `GET /api/capabilities/forgejo/connection` | One, named by its login; "Not set up." when off, and the card's "disconnected" line when revoked |
| Moltbook | `GET /api/capabilities/moltbook/connection` | One, named by its account; "Not set up." when off |
| Connectors | `GET /api/connectors` | One per SDK connector listed; none when none is listed |
| Desktop app | the `daemon` block of `GET /api/observer/continuity`, which Connections already reads | One; after a failed refresh it says **Couldn't check** with the last state seen, never that state as current |

- **Same words as Settings.** The status lines come from
  `frontend/src/lib/accountStatus.ts`, which the Accounts cards use too, and
  from the connector card's own `cardView`. The list reads the same sources
  as Settings → Accounts; a test checks that every Accounts card has a source
  here and every row opens an Accounts card that exists. The readers are in
  `frontend/src/lib/connectionsOverview.ts`; each checks its payload as the
  card does (Calendar and Gmail with the cards' own validators), and a payload
  it can't read counts as a failed check. When Telegram reports a problem, the
  line says so beside the raised pill.
- **Order.** What needs attention first, then anything that couldn't be
  checked, then what is connected, then rows still checking, then what isn't
  connected; Accounts order within each.
- **States.** Each source's row says **Checking** until that source answers,
  then fills in at once; a slow source holds only its own row. A source that
  fails shows a **Couldn't check** row and the others still show; when none
  answers, one line says so with **Try again** (the desktop row still shows).
  Once every row has answered and nothing is connected, an empty state whose
  one action is **Open Settings → Accounts**; it never appears while a row is
  still checking.
- **Reading.** Each source is read once when Connections opens and again on
  **Refresh** (which also re-reads the desktop app's continuity); there is no
  polling, timer or time limit. **Refresh** is never disabled: it aborts the
  reads in flight, leaves their response bodies unread and ignores their late
  answers. While a refresh reads, each row keeps its last answer, marked busy,
  until its new answer lands, so rows don't jump and a focused button stays;
  when **Try again**'s alert goes, focus moves to **Refresh**. Leaving the
  section aborts the reads the same way. The list is not shown when you're
  signed out, so a signed-out cockpit makes none of these reads; while the
  sign-in check is still running, its place is held and nothing is read. A
  sign-in check that fails for another reason (a server error, the network or
  its time limit) still shows the list.
- **Accessibility.** The rows are a list named **Connections**; the pill's
  word is text; each action's name keeps "Open in Settings" and adds the
  service and account, such as "Open in Settings: Gmail, x@example.com".
- **Below the list.** **Permissions: what Seraph is allowed to do** (the
  grants panel), **Seraph's presence** (the presence animation),
  **Desktop app and Telegram capture** (the desktop shell, its continuity
  details and the Telegram capture form) and **Last item you selected
  elsewhere** (the **Selected item** inspector; nothing in Connections selects
  an item) are closed folds that mount their content when first opened.
  Their contents and loaders are unchanged. The floating Windows workspace
  (More → Workspace windows) shows these panes as windows, as before.

### Cockpit navigation and canonical inspector

The bounded cockpit capability provides six persistent cockpit sections: **Home**,
**Inbox**, **Work**, **Goals**, **Library**, and **Connections**. These select
existing cockpit surfaces and retain the conversation, selected task, and
window layout. Home uses one authenticated local metadata snapshot with six
sections: next steps, pending approvals, recovery and Unknown work, active Goals,
programme progress, and prepared results. Each page contains at most 20 items in
aggregate. Pending approvals are separate from prepared results. Exact Goal,
Task, output Attempt, programme, approval, Inbox decision and original-method identities open
existing owning inspectors; the metadata snapshot releases no private bodies. Pending
or snoozed Inbox decisions use safe source labels; only proposed opportunities
count as decisions. Active Goals show bounded titles, and exact current selected
Goal context retains its existing status and criterion.

Home preserves server order within each section. Explicit pagination retains the
original as_of and opaque continuation, which expires after five minutes or
the original operator-session cutoff. Each page rechecks current metadata and
excludes newly created work; an existing decision may become eligible. Original
anchor changes or expired authority require an explicit fresh snapshot. Failed or degraded refreshes retain confirmed rows and
timestamps as historical metadata; a confirmed blocked source displays its
current state. Missing metadata does not establish empty work or readiness.
Current Root metadata remains available without stable-identity enrollment,
while unsupported programme or method sources stay visibly blocked or Unknown.
Recovered Task history grants no recovered Goal, programme or method access.

An originally admitted method tuple is historical evidence. Canonical scalar
lifecycle and pointer metadata can show active or rolled-back history, but do not
establish current private-body authenticity, suppression parity, execution
readiness, rollback permission or measured improvement. Known deletion,
suppression or unavailable metadata removes the method navigation target; the
owning inspector rechecks its full private-source predicate before release or
control. Programme next-digest timing is a passive quote for the original
snapshot and timezone, never a promised inference run or renewed standing work.

Home and Inbox attention return keyboard focus to their originating context.
Recovered history remains read only. Exact output inspection retains the selected
original Attempt and reports its absence rather than substituting a newer one.
Pending approval timestamps retain their UTC expiry instant. Verified GitHub
readback converges the original latest attempt only while the original owner,
Goal and connection authority remain valid; authority changes preserve settled
effect truth and a specific blocked Task reason. Cost recovery links to Settings
only after the owning API advertises the exact job/Goal control. See
[Attention and Recovery](./attention-recovery.md).

Focused component checks and retained authenticated public-API responses verify
Home's local metadata bindings and native Task inspector routing. These controlled
transport receipts do not establish a new rendered browser journey or live
external usefulness.

The earlier attention/recovery journey is mechanically verified through real ASGI HTTP/WebSocket handlers and retained SQLite/artifacts, with intercepted public-source/GitHub transport and an explicit server-side test permission. Recreating that ASGI app against the same database proves persisted recovery. The bounded tested-publication profile separately verifies a managed backend restart, native Git production, response-loss recovery and explicit capacity closure against retained SQLite/artifacts, with simulated GitHub HTTP and non-local sockets denied. Governed GitHub Settings creates finite Root-bound write consent; the attention UI does not create it. Readback and capacity closure use separate explicit acknowledgments and preserve Unknown effect, cost and no-learning truth after consent stops or the Goal changes. Live external usefulness remains unverified.

This remains **Partial**; live provider and external-account usefulness remain
explicitly **external-unverified**.

Connections labels Seraph presence (in its **Seraph's presence** fold) as unknown until a complete continuity
payload has been confirmed. A failed refresh retains previously confirmed
values with explicit stale and last-confirmed labels. Missing metadata does
not establish a clear queue, ready reach, or active proactive guidance; the
operator can continue using Work while continuity metadata is unavailable.

Inbox has one active owner for the candidate list and selected inspector.
Selected detail reads at most 20 append-only action receipts, with explicit
history truncation. New optional action reasons are bounded and server-redacted;
legacy receipts show unavailable reasons rather than invented explanations.
The receipt projection preserves action response and exact replay semantics.
Last-known evidence remains readable during a failed refresh, while actions
require current confirmed detail. Page-scoped filters do not claim global
search. Accepting a follow-up opens its existing Triage task for review; it does
not authorize execution. Work shows the Inbox origin only after an
authenticated candidate lookup confirms the exact accepted task relation;
the origin link returns to that decision. Inbox owns disposition controls and
the adjacent evidence inspector remains read-only.

Library reads canonical records through authenticated, owner-session-scoped
`GET /api/memory/records` and `GET /api/memory/records/{id}`. Search is literal
SQL text matching with bounded pagination; it performs no embedding or model
request. The list is metadata-first. Selecting a record loads redacted content,
bounded provenance, source/conflict state, and authorized task, artifact,
readback, and audit references. Explicit history can inspect superseded or
archived records; tombstoned, ownerless, and foreign-session records are not
discoverable. This session boundary does not establish cross-login identity
continuity. Task-linked artifact and readback references open the existing
Work evidence route. Artifact inspection requires the authenticated job,
parent lineage, identity and digest; a parent readback effect is matched by
its exact effect and content digests rather than a fabricated artifact handle.
Evidence-load failures appear in Work with a bounded explanation and retry
guidance, including when the advanced operator pane is closed.

Ordinary correction, pin, and archive/redact use existing canonical memory
controls with a reason and an authoritative refresh. Strong deletion uses the
separate acknowledged delete/export live control; archive is not deletion.
Reviewed task learning opens the existing Work Board memory review. Its signed
proposal and correction path supplies later comparison authority; a generic
text correction does not acquire that authority. No automatic learning follows
from opening Library, Home, or Inbox.

These are the intended post-merge contracts. Milestone PRs carry branch-specific
validation until the reviewed epic PR lands on `develop`; live provider quality
and external-account behavior remain explicitly unverified.

**Shipped foundation:** Seraph owns canonical local memory and can augment
retrieval through guarded provider integrations.

Since ADR-035 (#1147 PR3d) OpenRouter embeddings are retired; the NEAR TEE
embedding slot replaces them but stays blocked by the ADR-035 evidence gate, so
recall is lexical (see "NEAR TEE embedding slot and memory re-index" above).
The paragraph below records the historical OpenRouter contract. On this branch,
remote embedding is a separately admitted OpenRouter
capability. Memory vector writes and vector search require an explicit
enabled v2 embedding slot (or the existing explicit legacy
`embedding_model=openrouter/...` configuration), exact-profile cost accounting,
and fresh embedding/health/latency proofs with measured dimension. If any input
is absent or stale, the vector path remains blocked and the caller must use the
clearly labelled lexical/degraded path; it must not recreate the historical
local 384-dimensional index or silently fall back to another provider. Existing
un-namespaced local vectors are retained as migration evidence and require a
tracked rebuild from canonical memory before they can be used again. The saved
slot selects the existing schema/provider/model/dimension namespace. Search
checks that namespace's measured geometry and usable index before making a
query embedding; a missing index returns lexical/degraded results without a
provider call, empty-table creation, or old-namespace fallback. Restart restores
geometry from current exact proofs. New indexing remains explicit; canonical
source and deletion/tombstone checks still apply across selection changes.

Those proofs are runtime prerequisites for enabling remote vector operations,
not merge prerequisites. Keyless tests and health checks cover the blocked and
lexical/degraded paths without making a provider call.

The accepted memory-boundary decision requires goals, approved facts, jobs, artifacts, checkpoints,
approvals, and audit records stay canonical in Seraph-owned storage. Graph or
external memory integrations remain advisory providers with provenance,
conflict, deletion, export, and failure handling. This boundary authorizes no
benchmark or model call during implementation or acceptance; follow the
Constitution's [standing no-evals direction](./00-project-constitution.md#no-evals-and-provider-free-implementation).

## Fixed reviewed local JSON formatter

**Status:** Partial; availability requires the installed reviewed program
revision and the declared host/profile proof. [ADR-013](./decisions/013-fixed-reviewed-local-tool-package.md)
defines one optional fixed package, `seraph.tool.json-format` v1.0.0, exposed as
`work.json-format.v1`. Work → **New task** → **Tidy up JSON** shows its exact manifest,
content digest, permissions and limits. Select a current Goal, review and
approve that exact package, then create a JSON task. The existing dispatcher
owns Ready/admission, priority and execution; there is no installer or registry.

Input is UTF-8 JSON up to 32 KiB; duplicate keys, non-finite numbers and excessive
structure are rejected. Output is sorted, two-space JSON up to 64 KiB. One
attempt has an original absolute deadline of at most ten seconds. The native
profile enforces namespaces, a syscall filter, single-process execution, two
CPU seconds, 128 MiB address space, bounded descriptors and 8 KiB stdout/stderr.
These are hard CPU-time/address-space bounds, not CPU-rate or RSS quotas. It
has no network, credential, model or canonical-memory learning permission.

The optional dependency profile supports native Linux x86_64 with the exact
reviewed CPython 3.12.8 closure. Other architectures, macOS, missing builds or
missing kernel enforcement visibly block this feature while the portable core
remains usable. Dependency metadata availability is not isolation proof: the
actual trusted supervisor/bootstrap must establish enforcement before package
work. Runtime traffic does not use Docker, a rootful service or a tunnel.

Preparation is an explicit offline operator task, separate from invocation.
Use the pinned [bubblewrap source commit](https://github.com/containers/bubblewrap/tree/2a76602a8c71f36c1527cf9fc3417d9149822e0c)
with Meson 1.9.1, Ninja and matching local libcap headers/library. Build in a
repository-local private directory with `selinux=disabled`, `man=disabled`,
`tests=false`, `bash_completion=disabled`, `zsh_completion=disabled`; leave
`assume_kernel` unset and verify its effective empty default. The approved
bubblewrap binary SHA-256 is
`c0dc10821e9dcc031535bac21100880c11cc50aceb32a877e6482fbeade80036`.
A differing binary remains Blocked pending review; Seraph does not install or
download a replacement during use.

Build the committed trusted C embedding launcher against the matching local
CPython headers/libPython, without a host-global install. From the repository
root, the reviewed compiler invocation is:

```bash
tool_python_prefix=$(backend/.venv/bin/python -c 'import sys; print(sys.base_prefix)')
mkdir -p build/916-embedding-r5
cc -O2 -fstack-protector-strong -D_FORTIFY_SOURCE=2 -Wall -Wextra -Werror \
  -Wl,-z,relro,-z,now -Wl,-rpath,/runtime/lib \
  -I "$tool_python_prefix/include/python3.12" \
  backend/src/execution/tool_package_launcher.c \
  -L "$tool_python_prefix/lib" -lpython3.12 \
  -o build/916-embedding-r5/isolated-python
sha256sum build/916-embedding-r5/isolated-python
```

The approved launcher digest is
`7712249fa2c8210edf803b94fe882cd2b7dbd2237af6172d8e5de3da94617b4c`.
Both approved digests come from a build on Ubuntu 26.04.1 x86_64 with
GCC 15.2.0, libcap 2.75, Ninja 1.13.2, Meson's default build type and a
CPython 3.12.8 built from the python.org release tarball; another compiler
or distribution can produce different bytes.
Before the interpreter starts, the launcher itself checks the platform, closes
inherited descriptors, sets the CPU, address-space, file-size, descriptor and
core limits, requires exactly descriptors 0-2, sets no_new_privs and installs
the reviewed seccomp filter. It then reads the fixed bootstrap and obtains a
bounded native hash seed before isolated initialization. The bootstrap uses no
extension module; it only verifies that enforcement from `/proc/self` before
running the package. No `/dev` device bind or package-controlled import path is
permitted.

Manually prepare `<canonical workspace>/artifacts/tool-package-runtime/json-python-bwrap-v1`
under private, owner-controlled ancestry. All directories must be mode 0700;
regular files mode 0600, with the launcher, bubblewrap and dynamic loader mode
0700. Copy only the fixed mapping returned by
`src.execution.tool_package_profile.expected_runtime_files()` beneath `rootfs/`,
plus the reviewed bubblewrap binary at `bwrap`. Create empty regular placeholders
`rootfs/input.json`, `rootfs/package.py`, `rootfs/out/result.json` and an empty
`rootfs/proc` directory. `profile.json` is a JSON object with exactly `schema: 1`,
`profile: "json-python-bwrap-v1"`, the pinned `source_commit`, `assume_kernel: ""`,
and `files`, mapping `bwrap` and each `rootfs/` closure path to its SHA-256.
No links, devices, extra files or writable directory entries enter the package
namespace. `inspect_runtime()` validates this complete closure; the operator
profile readback reports a block if any dependency differs. The actual OS
preflight and attack receipts remain required before claiming containment on
a new host. Private test receipts are evidence, never provisioning inputs.

After execution, the task inspector shows cleanup and **no_learning**. **Read
verified JSON output** reopens the exact physical artifact and serves it as
`text/plain` with `nosniff`; React displays literal text. Cancel records the
original attempt's intent and waits for actual supervisor reap. If a response
is lost, the bounded request remains in owner/session/task-scoped storage;
manual refresh clears a pending cancel only after matching canonical
attempt/fence/intent readback. Cleanup truth is shown separately from intent.

**Inspect and recover original output** can adopt only the exact reserved,
finished output with actual reap proof under the original Root/Goal/permission
and unexpired deadline. It creates no process, attempt or renewed allowance.
Missing ownership, uncertain cleanup, an active lease or an expired original
deadline stays Blocked/Unknown with an explicit reason. Produced but unadopted
bytes may remain private audit evidence; they do not authorize Done or learning. Positive artifact and verified-output receipts commit together with native success only after the same writer rechecks current Root, Goal, attempt, lease and cancellation authority. Physical output and artifact metadata are staged before that writer; a late correction retains cleanup and produced audit bytes without adopted success.
Pause/revoke/quarantine fence new work and late adoption; completed verified
output remains read-only history.

The authenticated managed acceptance used actual local API/lifecycle review,
approval, task creation, native OS execution, SQLite/artifact readback and a
same-Root cold restart through `manage.sh`. The original output remained
readable in the literal UI after restart, with one attempt and its unchanged
deadline. Separate actual SQLite cases prove cancellation, logout/current Goal
revocation, finished-output recovery and lifecycle contention. No provider
transport was intercepted or contacted, and no macOS isolation proof is claimed.
Availability requires the installed reviewed program revision and the selected
runtime's verified readiness; new-host containment still requires its own proof.

## Actions, Workflows, And Extensions

**Shipped foundation:** tools, workflows, skills, runbooks, starter packs, MCP
integrations, connectors, approvals, activity receipts, workflow history, and
extension governance exist in the current codebase.

**Partial:** breadth and deterministic receipts are not equivalent to a fully
durable or isolated runtime. The target gives every capability typed
inputs/outputs, permissions, limits, checkpoints, artifacts, and visible
receipts without depending on an external coding-agent runtime.

The earlier command-backed runtime direction from
[#613](https://github.com/seraph-quest/seraph/issues/613) and
[#615](https://github.com/seraph-quest/seraph/issues/615) is explicitly reversed
by Epic #736 and removal issue #739. Those tickets remain historical evidence,
not current setup guidance.

## Remote inference admission

The accepted #775 phase uses one shared bounded `remote_inference`
admission lane: the active request finishes, then the highest-priority ready
request runs. Interactive work outranks scheduled and background work. Queue,
consent, cancellation, and uncertain remote outcomes remain operator-visible.
On revisions containing the independently reviewed
[#1031](https://github.com/seraph-quest/seraph/issues/1031) repair, async,
synchronous and streaming execution retain that same serial lease after positive
provider callback completion until the charge is recorded and canonical
readback finishes. Since #1284 a missing or high charge no longer holds the
lease: it is released once the provider callback has finished, whatever the
billing lookup returned. Known charges stay known when current authority later
prevents result adoption. Positive
never-contacted denial proof retains its existing quiescence journal. Isolated
scripted-transport receipts establish these ownership mechanics, not provider
availability or model quality.
Since #1284 ([ADR-037](./decisions/037-no-local-cost-limits.md)) admission
reads no dollar amount. A request to NEAR goes through these steps, in order:

1. Local checks: configuration readable, egress not revoked, slot configured
   and enabled, purpose consent current, key present, catalog receipt bound,
   capability proofs present, request shape and size valid, at least one second
   left before the deadline.
2. Broker admission: queue bound, one in flight, per-owner outstanding count,
   priority order.
3. Request record: one ledger row with the consent digest, owner, job and UTC
   month. Its bound and ceiling columns are written as `0` and its owner ceiling
   as null.
4. Contact: under the same writer lock the current policy digest is rechecked.
   A changed or revoked policy produces the durable "never contacted" denial.
5. Provider call.
6. Billing lookup, best effort within the remaining deadline. A price sets the
   row to `settled` with `actual_cost_microusd`; no price sets it to `unknown`
   ("not priced yet").
7. The lane is released when the provider callback has finished, whatever step
   6 returned.
8. The result is adopted if the policy digest and owner session are unchanged.
   Cost plays no part.

The canonical job repository owns these request records and their original UTC
month, which only groups spend for display. The deployment owner does not
change with login, enrollment, or root identity. Actual OpenRouter account
`usage.cost` rounds upward to whole micro USD; upstream BYOK charges and credit
purchase fees are outside this accounting scope. There is no spend ceiling,
per-request reserve, monthly period review, clock-correction review or overrun
latch: a new month, a charge of any size and an unpriced request all leave the
next request admitted. Spending limits are set in the NEAR account. Older
settings history entries for period reviews, reserve reviews and ceilings stay
in the hashed account record unchanged and are ignored.

`GET /api/settings/model-fabric` and `/api/settings/model-fabric/accounting`
return `inference_accounting` with `status` (`ready`, or `unavailable` when the
ledger is unreadable), `period_id` (the current UTC month), `spent_microusd`
(settled charges of that month), `unpriced_requests`, `history_verified`,
`operation_count`, `operations_truncated` and `operations`. The former
`ceiling_microusd`, `remaining_microusd`, `reserved_microusd`,
`unknown_microusd`, `committed_microusd`, `authorized_period`,
`period_high_water`, `period_review`, `request_reserve_review`,
`overrun_max_cost_microusd`, `unreviewed_overruns` and `settings_revision` keys
are gone. `inference_lane` in the status keeps `max_queued`, `max_inflight`,
`max_outstanding_per_owner` and `max_retries`. `/api/runtime/status` no longer
reports `cost_ceiling_microusd`, and no readiness reason or chat error `code` is
a cost code. `POST /api/settings/model-fabric/accounting/period` is removed
(404; a stale tab is fixed by a refresh). `POST
/api/settings/model-fabric/accounting/settle` stays and only records a charge
for one request (operation/job identity, evidence digest and an idempotency
key). A manually declared amount stays externally unverified and cannot revive
a grant, resume a job, or adopt output; nothing waits on it. Settings shows
this as **Spend history**: the month total, the request list with state
`priced`, a not-priced label (answered, no answer, or outcome unknown), `in
progress` or `not sent`, and the optional **Record the
charge** control. Once a history gap is recorded (`history_verified` false; it
does not return to true) it also says "Spend history may be incomplete since
&lt;date&gt;", dated from `history_gap_since`; nothing is blocked.
Deployment-wide egress revocation preserves credentials and cost history;
re-grant requires an explicit current settings revision.

The managed launcher retains one profile descriptor at
`docker-data/<dev|prod>/workspace-lifecycle`, independent of the configured
workspace path, outside the restorable root (Docker mounts it at
`/app/workspace-lifecycle`). A different or empty root cannot initialize a
second ledger account under an existing deployment descriptor. Legacy receipt
migration runs under the existing maintenance fence. Restore and rollback must
retain the latest ledger matching its external high-water witness before
promotion. Missing mount proof or a deployment-binding mismatch visibly blocks
billable egress; that is a consent fence. Since #1284
([ADR-037](./decisions/037-no-local-cost-limits.md)) a missing or rolled-back
witness, a stale ledger, or a crash between witness persistence and SQLite
commit no longer blocks inference: the ledger reseals from its current rows and
records a history gap (see **Ledger verification** above). The
trusted directory retains one bounded content-free transaction checkpoint.
With the runtime stopped, `./manage.sh -e prod accounting-reconcile --confirm`
repairs only the exact base revision and witnessed digest under the existing
maintenance fence. It retains every request record and recorded charge and
changes no job execution or grant authority. Arbitrarily older snapshots still require
the latest retained ledger rather than this one-transaction delta. This
does not claim tamper resistance against a host administrator replacing every
trusted store.

The retained receipt also binds the owning configuration's monotonic egress
epoch and digest. Copying older settings blocks inference; restore and rollback
publish the archived policy revoked at a newer epoch before promotion. Only
`egress_revoked`, `egress_revision`, and `egress_revocation_key` may differ from
the archived policy during this reconciliation, and staged bytes must match
the trusted digest. Every other canonical file and policy field retains its
archive hash check. `./manage.sh -e prod accounting-reconcile --policy --confirm`
repairs the latest interrupted publication; a pending active publication
becomes revoked and needs fresh current-revision settings review. The former
`accounting-reconcile --period` month review is removed with the period gate
(#1284); `accounting-reconcile` and `accounting-rebind` stay. Managed
`accounting-rebind --from-root /absolute/prior/root --confirm` fences both roots,
retains the latest ledger and its spend history, revokes copied provider
authority, then changes the descriptor binding. Restore and rebind still
refuse a target that would drop or roll back a request record, or that holds a
foreign or newer ledger (the "liability regression" refusals): since #1284
those records protect at-most-once execution, not money. Spend history is
carried. Every ledger-linked job must
match the source's immutable invocation and authority bindings. Existing and
missing target rows receive source evidence in a blocked state with no lease
and a revision/fence newer than both generations; conflicting or missing source
jobs reject the transaction. Exact interrupted retry retains that fresh fence
and preserves audit/FK rows. It grants no job execution.

The managed local stack has the same commands under `local`
([#1277](https://github.com/seraph-quest/seraph/issues/1277)). They resolve
`LOCAL_WORKSPACE_DIR` and `docker-data/dev/workspace-lifecycle` through the
same `manage.sh` resolution that `local up` uses and run the backend's own
interpreter. When `LOCAL_WORKSPACE_DIR` moves (for example from
`/tmp/seraph-dev-data` to `~/.seraph/dev-data`), the descriptor still names the
prior root, so chat fails with `accounting_deployment_binding_unavailable` and
`local up` prints the recovery command. The binding stays a block under ADR-037
because it is a consent fence: it stops a restored, copied or moved workspace
from switching a revoked egress consent back on. To recover:

```bash
./manage.sh -e dev local down
./manage.sh -e dev local identity            # accounting_continuity_reason_code names the block
./manage.sh -e dev local accounting-rebind --from-root /absolute/prior/root --confirm
./manage.sh -e dev local up
```

Then re-consent to provider policy in Settings. The prior root must still
exist. The rebind behaves as in production: it retains the ledger and its
spend history, revokes provider policy and grants no job execution.
The local backend does not hold the maintenance lease, so `local identity` and
`local accounting-rebind` refuse while any part of the local backend is still
up (PID or Seraph listener). `local workspace-status` prints the read-only
lifecycle receipt at any time. `local status` still reports the stack. The
production `identity`, `status` and `accounting-rebind` commands stay
`-e prod` only.

The typed durable job contract persists a monotonic row revision alongside its
owner fencing token. Claim, heartbeat, expired-lease transfer, and terminal
transitions are compare-and-swap writes against the expected state, revision,
and fence. Lease-bound receipt and transition writes also check the expiry in
the database update predicate. Startup recovery runs before scheduler
registration and marks work with an unresolved effect as
`unknown_external_effect`; an operator must record a typed effect-specific
destination readback before the job can be requeued. Since #1284
([ADR-037](./decisions/037-no-local-cost-limits.md)) an unpriced provider charge
no longer produces `cost_liability`. That status stays valid and readable for
jobs already in it: their reconcile/settle control keeps working, and settling
is optional (the operator can also retry or dismiss them). Approval resume no
longer compares the job's declared `budget_digest`; the column is kept, new
jobs write null, and an approval granted before the upgrade is not refused as
stale. Failed jobs with an unresolved effect use the same exact-effect
reconciliation path, while deadline-expired or attempt-exhausted retries are
rejected. Corrupt or missing effect history on an effect-bound failure blocks
retry. A concurrent duplicate admission returns the original durable row after
the unique idempotency fence, and the legacy projection cannot reset or
finalize a typed job. Calendar and Mail typed jobs may recover a never-contacted
reservation through the existing Work Board artifact and attempt binding,
current original root/session/grants/policy, immutable input digest, and
unexpired deadline. Their reservation identity and priority order remain
stable. Digest-only ephemeral callbacks remain visibly blocked after restart;
contacted work never auto-replays. This bounded slice remains Partial: live
provider quality and billing evidence, and managed Docker deployment receipts,
are separate operational evidence. It must not be described as exactly-once or
crash-proof execution.

## Failure And Recovery

### Fixed private Moltbook browser read profile

[ADR-018](./decisions/018-fixed-moltbook-private-browser-read.md) accepts one
optional private Home document read through actual isolated Chromium and the
existing owner connection. The bounded implementation has mechanically
verified local authenticated TCP, Chromium, encrypted readback and operator
controls; it is not Shipped production-account truth. Normal production execution
is hard blocked: providing a key or consent cannot enable live Home. Activation
requires separately authorized effect, identity linkage and account/site evidence
and a reviewed production execution path. Existing registration keys and claim
material are outside local validation; the fixed agents/me alternative remains
an unimplemented fallback, never a silent replacement for approved Home.

The separately unchecked finite consent names account summary and own-post
activity fields and explains that the complete Home response is fetched while
role/unrelated instructions are discarded. Home may deliver/consume a due
briefing and produce access bookkeeping; it is not side-effect-free and grants
no role invocation, heartbeat, notification mark-read or business mutation.
The fixed native job allows one Home contact and two identity checks, no redirect,
refresh or replay after possible contact, with private field citations and
explicit no_learning. Unknown contact/cleanup remains visible and reserved until
positive exact settlement. Local acceptance requires an actual authenticated
local TCP site and real Chromium; those receipts cannot waive production gates.
One immutable Home source envelope binds each field's explicit source reference,
JSON pointer and value digest within 16 KiB provenance. Only the allowlisted
result is retained encrypted (64 KiB plaintext/96 KiB ciphertext); discarded
role text, unrelated feeds and raw headers stay ephemeral. Private readback
requires current Root/Goal/connection authority and never grants model context.
Original job history and exact applied-request replay stay read only after a
cold restart; a new execution cannot inherit the prior deadline or consent.
Expired or revoked authority denies private decryption. In-flight cancellation
can positively close Chromium while transfer closure remains Unknown; that
uncertainty keeps the exact reservation and browser lane quarantined. Local
response fixtures and Linux-host proof establish neither production effects nor
macOS host readiness, and no measured-quality or learning claim is made.

### Optional Moltbook adapter profile

The bounded `work.moltbook.v1` adapter uses **Settings → Accounts → Moltbook → Details** and
existing owner Vault, Goal, approval and durable-job records. Linux and macOS
core operation does not depend on Moltbook. Selecting a Vault credential is
local configuration with no Goal or remote-use permission implied. Account
registration and human claiming remain explicit owner setup on the official
service. Seraph does not automate email, identity checks or challenge solving.
Keys never enter prompts, generic skill HTTP calls, logs or output artifacts.

Local metadata refresh never contacts Moltbook. Explicit consent binds the
current login, Goal revision, connection revision, credential and named actions,
with personal noncommercial use and no redistribution. Explicit account inspect
establishes claimed or pending truth. Reads produce private literal JSON with
no learning; feed defaults to one item. Oversized or unsupported metadata blocks
visibly rather than being silently truncated into success.

Public introduction posts/comments need a completed public `introductions`
community receipt from the same authority within five minutes, acknowledgment
of community purpose and exact draft approval. Content verification retains
the same job: the human supplies a two-decimal answer and separately approves
that answer for the original content, challenge and expiry. The immutable
300-second job has one attempt and at most six contacts: one status GET, three other
fixed GETs, one creation POST and one verification POST. Restart, approval and
manual answer never renew those allowances.

The [official API instructions](https://www.moltbook.com/skill.md), checked
2026-10-03, document community feed/comment listings and verification.
Verification or exact-ID readback alone cannot establish public visibility.
Post publication requires exact-ID membership in one bounded public community
feed page (at most ten items), then one exact-post GET matching the full approved
text, verified ID, author and community. A truncated feed preview is membership
evidence rather than full text. Comments retain the bounded target-comment
listing and exact parent check. All contacts remain inside the original
six-contact/deadline allowance; explicit hidden/private/removed metadata rejects
adoption. An absent item remains
unconfirmed. No invented positive visibility field, extra pagination, alternate
origin or retry is used.

Before replying, one bounded feed page from the reviewed public introductions
community must contain the exact target once; direct-ID access alone is not
public permission. Explicit pending/failed or hidden targets block before any
POST. This replaces the direct target GET within the same three-GET allowance.

Controls retain the exact request in owner/login-scoped session storage before
POST; corrupt or unavailable storage prevents submission. Execution binds its
action ID, phase and fence. Replaying creation reconciles only that request,
even when verification has since been approved. Local refresh clears pending
controls only from matching canonical receipts. Cancellation commits intent,
fences further contact/adoption and waits for actual transport closure. Known
remote content remains, never deleted. Unsettled contact stays Unknown with
operation capacity held; an empty process registry or expired lease is not
cleanup proof. Explicit recovery inspects an existing wait or adopts exact
original output after trusted readback and physical digest checks under current
authority; it never repeats HTTP. Provider cooldowns persist without automatic
retry. Transport closure does not claim forced termination of system DNS threads.
Definitive failed preflight reads retain their HTTP status and response digest.
When no creation or verification POST occurred, all read receipts are settled,
the owning worker has verified awaited transport closure, and current authority
still matches, the original capacity slot is released. A 429 cooldown remains
in force: the complete failed GET receipt and its once-observed bounded cooldown
are committed atomically; the connection API reports the absolute cooldown
with an explicit UTC offset. This also holds when another service has requested
cancellation. That settlement preserves every original authority check except
the cancellation and existing-cooldown contact fences; it authorizes no contact
or output adoption. Cancellation releases a settled 429 slot only with matching
original connection, revision and credential binding plus canonical cooldown
covering the observed expiry. Stale Goal or Root cannot establish that proof,
so the slot stays visibly held. Later work requires an explicit new admission
after the cooldown expires. An
uncertain transfer or authority drift retains capacity for explicit inspection.

Independent bounded review required public-list visibility proof and durable
cooldowns; those fixes control this operator contract. The October 3 managed
CPU-host journey used actual authentication, owner Vault, Goal, two exact
approvals, native jobs, SQLite, private artifacts and literal UI output. Only
the Moltbook HTTP boundary was intercepted. The same original operation was
read back after a managed cold restart, expired original consent and an exact
admission replay, with no new provider contact or deadline renewal. A bounded
owner/login-scoped job reference supports explicit local refresh after reload;
it stores no credential, content or verification secret and grants no authority.
Completed exact admission replay is read-only; new work still requires current
consent and source review. On October 4, 2026, the human-claimed `seraphquest`
account published one transparent introduction; its full public post and feed
membership were verified at [the published post](https://www.moltbook.com/post/9637612d-bb5b-458e-9cdb-0d52e27fe48a).
One bounded feedback GET returned seven comments, treated as untrusted external
content. The original native Unknown state, history and reservation remain
unchanged; the subsequent full-readback correction is independent of that
original job. Availability depends on the installed reviewed `develop`
revision. This single event establishes no general provider quality or
usefulness claim.

- Trust effective API/UI state, not a default provider label.
- Keep settings usable through partial metadata failure and show last-known state.
- Treat Codex/Desktop LAN failures as an environment limitation when an
  operator-shell receipt proves the route; do not redesign around an SSH tunnel.
- Never describe branch-local or target behavior as Shipped before merge and
  validation on `develop`.

## Next Reading

- [Project Constitution](./00-project-constitution.md)
- [Development Status](./STATUS.md)
- [Documentation Contract](./08-docs-contract.md)
- [ADR-004: GPU Core And Paired Mac Edge](./decisions/004-gpu-core-mac-edge-topology.md)
- [ADR-008: Portable Core And Consented Context](./decisions/008-portable-core-and-consented-context.md)
- [ADR-006: OpenRouter-only inference phase](./decisions/006-openrouter-only-inference-phase.md)

### Exact Forgejo issue and comment forms {#exact-forgejo-issue-comment-forms}

[ADR-029](./decisions/029-profiled-browser-interactions.md) adds two reviewed
form profiles on the same fixed Forgejo connection: `forgejo.issue-create.v1`
(new issue in an owned repository) and `forgejo.issue-comment.v1` (comment on an
existing ordinary issue). In Settings → Accounts → Forgejo → Details, after the backend session job,
explicitly activate the profiles you want (activation contacts no provider and
grants no POST). Prepare a form with its literal title/body: Seraph reads the
exact form with scripts disabled and shows a protected literal preview. A
separate unchecked approval then allows one native POST, followed by an exact
numeric API readback of the new issue or comment. Reconfiguring the account,
changing or re-activating profiles, revoking the connection or editing the value
invalidates the approval before any provider contact. A lost response stays
Unknown; reload and execute replay only inspect history, and GET-only recovery
needs a trustworthy exact ID, never listing or search. Both profiles launch
Chromium with its own sandbox and block if the host cannot provide it.
`backend/scripts/run_forgejo_form_fixture.py` runs the actual journeys against a
disposable local Forgejo 15.0.9. Production Codeberg remains blocked.

### Exact Forgejo issue title transaction profile {#exact-forgejo-issue-title-transaction-target}

[ADR-021](./decisions/021-exact-forgejo-issue-title.md) accepts one ordinary-issue title edit through the real Forgejo v15.0.9 editor, using backend-only session secrets and an exact separately approved title. The bounded profile has actual signed local Forgejo, Chromium, canonical job and cockpit evidence; availability requires the installed reviewed program revision. Live Codeberg is mechanically blocked pending a separate reviewed account/site/version activation path. Providing a key cannot enable live execution. Provider title history and notifications remain; the provider offers no atomic revision CAS or idempotency key. A lost response stays Unknown, read-only observation never resubmits, and reversal requires a new exact approval. Configuration grants neither Goal budget nor mutation permission.

In Settings → Accounts → Forgejo → Details, select an owned Vault credential and active Goal, explicitly grant read consent (it lasts until you revoke it, change the connection or log in again), and run the bounded backend session job. The title preview shows exact old/new titles and numeric repository/issue identity before a separate unchecked approval and one Save. Jobs retain their original deadlines and exact request identities across reload and restart. An exact historical retry returns the original receipt without another provider contact. A separate acknowledged GET-only recovery reports the observed title while retaining the original Unknown and reservation; equality cannot establish attribution. The live original Root may explicitly withdraw an accepted job with a protected never-started journal, zero attempts/fence and no lease, execution request, contacts, effects or output, even after provider READ revocation, credential rotation or an owned Goal correction. This SQL-only withdrawal grants no execution and cannot release a started Unknown job. Revocation invalidates usable session authority and current private reads, and clears the fetched output display. Every outcome records `no_learning`; local mechanism evidence makes no live-account or quality claim.

### Ground-up `@seraph/pixel-ui` console and Tauri 2 desktop (`#1626`) {#pixel-ui-and-tauri-desktop}

Under Epic [#1622](https://github.com/seraph-quest/seraph/issues/1622) Phase 3
([#1626](https://github.com/seraph-quest/seraph/issues/1626)), the shared
`packages/pixel-ui` (`@seraph/pixel-ui`) package renders both the web cockpit
(`frontend/src/App.tsx` via `frontend/src/lib/pixelWebBridge.ts`, retiring
`CockpitView.tsx`) and the Tauri 2 desktop application (`seraph-rs/apps/seraph-app`
via `src/tauriBridge.ts`):

- **Four views and compact HUD:** `Sanctum` (true single-chat stream, pending
  approvals, tool-stream cards, push-to-talk + barge-in composer), `Quest Log`
  (goals tree, guardian opportunities, and Coach check-in launcher targeting
  Sanctum), `Codex` (canonical memory, fact proposals, and end-of-day reports),
  `Armory` (MCP servers, `seraph.plugins.yaml`, progressive skills, native voice/
  `vocabulary.json`, theme switch, and `SettingsPanel`), plus `FloatingHudView`
  (`?mode=hud`).
- **Native audio and macOS `NSPanel` bridge:** `seraph-rs/crates/seraph-core`
  manages `DesktopConfig`, `VocabularyConfig`, PCM16 WAV framing/RMS calculation,
  the `/ws/voice` Rust client, and embedded `seraph-daemon` / edge `mcp-bridge`
  lifecycle. On macOS, `src-tauri/swift/SeraphMacBridge/` configures a pre-warmed
  `[.nonactivatingPanel, .borderless]` `.statusBar` `.canJoinAllSpaces` `NSPanel`
  with Carbon `HotkeyMonitor` (`Option+Space` default) and native `AVAudioEngine`
  capture/playback (`WhisperKit` ANE CLI or on-device `SFSpeechRecognizer` with
  `vocabulary.json`, falling back to `jupyter` CPU-only `/ws/voice`). On Linux,
  `platform_linux.rs` uses `cpal` and `tauri-plugin-global-shortcut`. Status:
  **Partial** (verified via TypeScript, Vitest, Rust workspace/clippy, and
  offline preview checks; live `NSPanel` GUI latency and Linux desktop execution
  remain operator-verified).

### Optional external MCP client connection (`seraph-mcp-serve`) {#external-mcp-clients-seraph-mcp-serve}

Optional external coding clients (Claude Code, Codex, and Antigravity) can call
Seraph's governed memory, facts, work-board, and local-draft layer over MCP via
`seraph-rs/crates/seraph-mcp-host`'s `seraph-mcp-serve` binary. Those tools act
strictly as **external callers**; Seraph does not depend on any of them for its
own runtime.

**Allowlisted tools and scopes:**

| Tool | Required scope(s) | Backend route |
| --- | --- | --- |
| `seraph_memory_search` | `memory:read` | `GET /api/memory/records` |
| `seraph_facts_read` | `facts:read` | `GET /api/memory/entities/{entity_id}/facts` or `GET /api/memory/records?kind=fact` |
| `seraph_workboard_tasks` | `tasks:read` / `tasks:write` | `GET/POST /api/work-board/tasks`, `GET /api/work-board/tasks/{task_id}` |
| `seraph_create_local_draft` | `drafts:create` | `POST /api/drafts/local` (`unsent_local_draft`, never auto-sends) |

Raw vault secrets, shell execution, and auto-send endpoints remain denied.

**Setup workflow:**

1. **Mint a scoped bearer token** via the authenticated operator API
   `POST /api/mcp/serve-tokens` (body `{"scopes": ["memory:read", "facts:read", "tasks:read"], "label": "dev-client"}`).
   The response returns the plaintext `token` once (`Cache-Control: no-store`);
   Seraph stores only its SHA-256 digest and metadata under
   `seraph/mcp-serve/<token_id>` and reloads active rows at startup. List
   active metadata with `GET /api/mcp/serve-tokens` and revoke with
   `DELETE /api/mcp/serve-tokens/{token_id}`.
2. **Prebuild the release binary** so the first `stdio` client launch produces
   no `cargo` build noise on stderr:
   ```bash
   ./manage.sh -e dev mcp-serve build
   ```
3. **Write a mode-`0600` token file from piped stdin** (plaintext tokens are
   never accepted on CLI argv and interactive tty reads are refused;
   `write-token-file` writes atomically with `O_CREAT | O_EXCL | O_NOFOLLOW`,
   `0o600`, `fsync`, and `os.replace`):
   ```bash
   ./manage.sh -e dev mcp-serve write-token-file \
     --path ~/.config/seraph/mcp-serve-token.json \
     --scopes memory:read,facts:read,tasks:read
   ```
4. **Render a secret-free client configuration** for `claude-code` (JSON),
   `antigravity` (JSON), or `codex` (TOML). The helper verifies that every
   referenced token file is a regular non-symlink file owned by the current user
   with mode `0600`, adds `--allow-tailscale-url` automatically when
   `--backend-url` targets an `https://<node>.<tailnet>.ts.net` endpoint, and
   embeds zero plaintext secrets:
   ```bash
   ./manage.sh -e dev mcp-serve config \
     --client claude-code \
     --transport stdio \
     --token-file ~/.config/seraph/mcp-serve-token.json
   ```

**Transports:**

- **`stdio` (default):** the external client spawns
  `./manage.sh -e <env> mcp-serve stdio --token-file <path>`. `manage.sh` scrubs
  ambient environment variables before `exec`ing `seraph-mcp-serve` and refuses
  `--token`/`--backend-token` on argv and `--*-stdin` in `stdio` mode.
- **Loopback `http`:** binds strictly to `127.0.0.1` or `::1` (default
  `127.0.0.1:7224`, endpoint `/mcp`). Requires distinct inbound (`--token-file`)
  and backend (`--backend-token-file`) tokens. Rendered HTTP configs reference
  `${SERAPH_MCP_SERVE_TOKEN}` / `bearer_token_env_var = "SERAPH_MCP_SERVE_TOKEN"`
  instead of embedding a secret.

**Session lifecycle and invalidation:** each minted `seraph-mcp-serve` token
is bound to its minting `operator_session_id` and `owner_principal_id`.
`POST /api/auth/refresh` updates that `OperatorSession` row in place
(`id == replace_session_id`, `replaced_by_id=None`) and inserts a separate
revoked tombstone row for the retired bearer hash, so in-place refresh keeps
bound MCP tokens active. Tokens are invalidated (returning HTTP 401
`mcp_serve_owner_unavailable`) on logout, idle/absolute session expiry, operator
identity revocation, explicit `DELETE /api/mcp/serve-tokens/{token_id}`, or any
replacement flow that sets `replaced_by_id` on the active `OperatorSession` row.
In those cases, mint a fresh token via `POST /api/mcp/serve-tokens` and rewrite
the `0600` token file.
