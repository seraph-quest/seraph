---
id: opt-in-bundles-and-coach-service
title: "ADR-041: Opt-in bundles and the coach service"
---

# ADR-041: Opt-in bundles and the coach service

**Status:** Accepted target under [#1471](https://github.com/seraph-quest/seraph/issues/1471) (parent epic [#1470](https://github.com/seraph-quest/seraph/issues/1470)), effective on the independently reviewed merge to `develop`. The same pull request adds the opt-in mechanism and an empty coach plugin; the coach's behaviour is **Planned** for the later children of #1470. [Development Status](../STATUS.md) owns what is shipped.

**Decision class:** Amends [ADR-036](./036-dsh-style-plugin-structure.md) §4 (bundle table) and §6 (profiles and patch rules). Every other ADR-036 rule stays in force, and so do [ADR-026](./026-all-plugin-cordis-architecture.md)'s trust boundaries, [ADR-035](./035-near-tee-hosted-inference-only.md), [ADR-037](./037-no-local-cost-limits.md), [ADR-040](./040-operator-own-model-server.md) and the [no-evals boundary](../00-project-constitution.md#no-evals-and-provider-free-implementation).

## Context

The operator wants the coach they use today (Keel) inside Seraph, as a part of Seraph they can turn on or off (#1470). ADR-036 cannot express that:

- **Bundles can only be dropped.** Every reviewed profile starts from a fixed bundle list. A profile may leave out the app bundles `seraph-cockpit`, `seraph-channels` and `seraph-edge` (`DROPPABLE_BUNDLES` in `backend/src/runtime_plugins/composition.py`, mirrored in `runtime/cordis/src/composition.ts`). No bundle is off until the operator turns it on.
- **Patches cannot add a service.** A patch layer may only change rows of non-pinned plugins, name a reviewed provider for an existing seam, or pick a value inside a row's schema (§6). A new coach service cannot come in that way.
- **No hot reload.** A profile change takes effect through drain, dispose and restart (§6, ADR-026). Since #1211 the managed supervisor runs the plugin tree, and the composition (`compose_application`) validates the profile once per start.

Seraph on `develop` at `7dd117d7` (2026-12-10): the composition validator is `profiles.compose_profile`; the operator patch layer is `<workspace>/composition.patch.json`; `scoped_composition` tells the Cordis child which bundles to leave out (`--drop=`); `cutover._selected_by_profile` keeps a left-out domain from being cut over; optional domain rows are added by `ownership.introduce_optional_domains_sync`; capability seams (`capability_seams.CapabilitySeam`) decide per process whether a domain may serve.

## Decision

### 1. Opt-in bundles

An **opt-in bundle** is a reviewed bundle that is off until the operator turns it on.

- **Declared** in the reviewed bundle catalogue (`profiles.BUNDLES`) with kind `opt_in`, next to `trust`, `core` and `app`. Each opt-in bundle has exactly one **enable row**, `<service>#enabled`, catalogued in `profiles.OPT_IN_BUNDLES`. Its plugins are listed with the droppable bundles, so a composition that does not select it tells the child to leave them out.
- **Off in every profile.** No reviewed profile lists an opt-in bundle, and a profile patch that sets an enable row is refused (`patch_opt_in_operator_only`). This is checked by code, not by convention.
- **Turned on only by the operator patch layer.** The operator adds `{"id": "seraph.coach.v1#enabled", "value": true}` to `<workspace>/composition.patch.json` and restarts. The value is a boolean; `false` and an absent row both mean off. The row has no environment base layer: no environment flag turns a bundle on.
- **Checked** by the same validator as every other row: the patch file's safety checks, the closed row-id grammar, a boolean value, no duplicate row. The bundle is then added to the composition's selected bundles in catalogue order, before any provider starts. Supervisor and worker use the same validated selection and fail startup on a mismatch.
- **Fails closed.** Wherever no composition was validated, including a process that never composed the application, an opt-in bundle counts as **not selected**. The parent and child must explicitly omit it in that case, including where the existing unscoped composition would have taken the whole reviewed package. A selected bundle serves only while its reviewed provider and mandatory dependencies are ready. Management-only entry can report selection and repair configuration but cannot activate the coach.
- **Shown** by the composition dump (`./manage.sh -e dev composition dump` and authenticated `GET /api/runtime/composition/dump`): the bundle with kind `opt_in` and status `selected` or `not_selected`, and an `opt_in` block naming the enable row, whether it is on, and which layer set it (`operator` or `default`). The offline dump reads the patch file and shows next-start selection. The running dump uses booted selection. Runtime status verifies provider readiness separately.

### 2. Turning it on or off is a restart

- **No hot reload.** The patch file is read once per start. Editing it changes nothing in a running Seraph.
- **The normal profile path.** On the next start, drain, dispose and start run as for any other profile change: the composition validates the patch, the managed supervisor starts the tree with the new scope, the boot cutover runs, the seams attach. A start with the bundle off never composes its plugins, so no coach route, job, timer or model call exists.
- **Nothing else moves.** Selecting or omitting the coach does not change any other plugin's spec or reviewed file hashes, so turning the coach on or off changes no other domain's owner, epoch or digest, and no work bound to another domain is invalidated.
- **The coach's owner row.** Its domain row `seraph.coach.v1` is added once to every inventory by the additive optional-domain rule, using the existing legacy initial state. The initial row grants no serving path. It is cut over to Cordis only at a start that selects the bundle and proves its plugin, as the other proof-gated domains are. Turning the bundle off leaves the row as it is, and turning it on again does not cut it over a second time. A Cordis-owned coach row whose plugin is not composed simply stays inactive. An already-retired workspace keeps its retirement marker throughout.

### 3. Data while the bundle is off

- **Kept.** Coach records live in the canonical store (`seraph.state.v1`), in tables the coach owns. Their schema is created by the ordinary additive migrations at every start, on or off, so turning the bundle on never needs a migration at an unusual moment, and turning it off never drops anything. Backups and restores include them like all canonical data.
- **No coach access while off.** The coach seam (`runtime_plugins.coach_seam`) refuses with the typed block `coach_bundle_not_selected` whenever the bundle is not selected, including in an uncomposed process. Future routes and consumers use the same seam. Coach records are outside global memory, search and evidence indexing. Canonical backup, restore and schema maintenance retain their existing authorities. Shared job records remain durable, and later Coach scheduling work must specify how pending jobs resume under current authority after re-enable.
- **Deleting is separate.** Turning the bundle off never deletes coach data. Deleting it is its own explicit operator action, added by a later child with a confirmation that names what is removed and says it cannot be undone, and an audit event. Goals are the one exception, as #1470 decides: they are ordinary Seraph Goals and stay visible whether the coach is on or off.

### 4. The coach service

- **Identity.** `seraph.coach.v1`, a new service definition owned by the coach plugin, in the `seraph-coach` bundle. This ADR adds the definition, an optional (`required: false`) readiness-only Cordis plugin of the same id with no service methods yet, the Python seam that decides whether it serves, and the domain row. Later children add methods; each one is reviewed as part of this seam.
- **Persistence.** Only through `seraph.state.v1`. The coach opens no database, file store or queue of its own.
- **Dependencies point one way.** The coach may consume the pinned `seraph-trust` services and, as an ordinary consumer, existing seams such as Goals. No plugin outside `seraph-coach` may require `seraph.coach.v1`. Optional projections can show selection and readiness through the composition view. Failure of coach's optional provider keeps the base app serving when its own mandatory dependencies are healthy.

### 5. Authority

Turning the coach on grants nothing.

- **No new authority.** All authority stays with the pinned `seraph-trust` services: principals, grants, approvals, consent and current-authority checks (`seraph.authority.v1`), the job and effect ledger, audit, the vault, and inference policy. Selecting the bundle grants no observation, egress, execution, learning or inference authority, and no consent.
- **Read and effect fences.** The coach seam checks selection before admission. Each authorized read and effect rechecks current authority and reviewed provider readiness at the existing state transaction or effect boundary under the owner epoch gate. A stale service handle or a queued job cannot carry prior readiness, ownership or consent across a change.
- **Its own consents.** Any later coach source (for example work evidence, #1477) or model use keeps its own consent flow and the existing routing contracts (ADR-035, ADR-040). An enable row is not consent and never restores a revoked one. Coach conversations follow #1474. NEAR attestation is owned by #1472.
- **Not a security switch.** The enable row selects a composition. It cannot carry credentials and cannot touch a pinned row, operator authentication or no-login.

### Amendments to ADR-036

- **§4 bundle table** gains a row: `seraph-coach` (opt-in): the coach service `seraph.coach.v1`; off until the operator turns it on (ADR-041).
- **§6 patch rules** gain one permitted row: the operator patch layer may set an opt-in bundle's enable row to a boolean. That is the only way a bundle is added to a profile's list. A profile patch may not set it.
- **§6 profiles:** every reviewed profile leaves every opt-in bundle off.

## Verification

This decision requires:
- source, path and link checks;
- `scripts/check_docs_contract.py` and `scripts/check_strategy_claims.py`;
- the docs typecheck and build;
- an independent Critic/Contrarian review, recorded on #1471.

The implementation in the same pull request must prove, deterministically and without network or model calls:
- with no enable row, in every reviewed profile, the coach plugin is not composed (the child's scope drops it) and the dump shows `seraph-coach` as `not_selected`;
- a profile patch that sets the enable row, a non-boolean value and a duplicate row are refused;
- with the operator patch on, the composition selects `seraph-coach`, the child composes and proves the coach plugin, and the coach seam is active;
- on a retired workspace with the bundle off, the seeded initial row cannot serve. Its first enable proves the Cordis plugin before cutover. Subsequent off/on restarts preserve the coach owner row's epoch and digest and the retirement marker. A fixture in the canonical database stands in for coach data until #1473 defines the journal schema. Unrelated domain owners, digests and epochs remain unchanged on every toggle;
- while off the coach seam refuses with `coach_bundle_not_selected`, also in an uncomposed process, and the unscoped launcher path cannot activate the coach;
- a mismatched scope, absent coach proof, and unavailable mandatory persistence cannot admit coach reads or writes. The operator-facing state identifies which condition blocked the service. When the failure is specific to the coach provider, the otherwise healthy base app continues serving. Later consumers must prove stale work cannot bypass the read and effect fences.

Acceptance of this decision is not runtime evidence of any coach behaviour.

## Consequences

- **One more kind of bundle.** Opt-in bundles are a small, closed extension of the bundle table. Each new one needs an ADR row like this one.
- **Toggling costs a restart.** That is deliberate: there is no hot reload, and the profile is validated once per start.
- **Downgrade.** An older release fails closed on the new `seraph.coach.v1` domain row (forward-only, like every optional domain) and refuses an operator patch that holds the unknown enable row. Going back needs the operator to remove the row and restore a backup from before the upgrade.
- **Later children only add behaviour.** Journal, conversations, cockpit, check-ins, evidence and phone (#1473 to #1478) add methods, tables and routes behind the coach seam; none of them changes how the bundle is turned on.

## Inspected sources

Seraph `develop` at `7dd117d7` (2026-12-10): `backend/src/runtime_plugins/composition.py` (`DROPPABLE_BUNDLES`, `scoped_composition`), `profiles.py` (`BUNDLES`, `PROFILES`, `validate_patch`, `compose_profile`), `composition_dump.py`, `cutover.py` (`_selected_by_profile`, `PROOF_GATED_DOMAINS`), `ownership.py` (`OPTIONAL_DOMAIN_INTRODUCTIONS`), `capability_seams.py`, `application.py`, `runtime/cordis/src/composition.ts` and `bootstrap.ts` (`scopeCandidates`).
