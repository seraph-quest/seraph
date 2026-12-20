---
id: session-low-risk-write-grants
title: "ADR-044: Session low-risk write grants and governed write bus"
---

# ADR-044: Session low-risk write grants and governed write bus

**Status:** Accepted under [#1683](https://github.com/seraph-quest/seraph/issues/1683) (parent epic [#1671](https://github.com/seraph-quest/seraph/issues/1671)), fulfilling the Release 3 D4 requirement for a dedicated accepted grant-schema decision before activating `SESSION_LOW_RISK` grant scoping in `S2`. [Development Status](../STATUS.md) owns what is shipped on `develop`.

**Decision class:** Establishes the canonical write-action grant schema (`GrantScope`, `WriteRiskTier`, closed `SESSION_LOW_RISK` allowlist, non-relaxation exclusions, and canonical `ConnectorWriteContract` / `ActionApprovalCard` boundary). Preserves [ADR-016](./016-exact-gmail-reply-send.md), [ADR-019](./019-exact-calendar-reschedule.md), [ADR-021](./021-exact-forgejo-issue-title.md), [ADR-026](./026-all-plugin-cordis-architecture.md), [ADR-034](./034-selected-desktop-draft-actions.md), [ADR-036](./036-dsh-style-plugin-structure.md), and the [no-evals boundary](../00-project-constitution.md#no-evals-and-provider-free-implementation). Does **not** activate proposed [ADR-042](./042-near-deployment-attestation.md).

## Context

Seraph requires every external mutation (sending mail, posting messages, rescheduling calendar events, publishing GitHub/Forgejo changes) to cross an exact payload-digest approval boundary with at-most-once execution and independent readback (`seraph.authority.v1`, `connectors/sender.py`, and existing Gmail/Calendar/GitHub/Forgejo owners).

During Release 3 Wave 0 ([#1671](https://github.com/seraph-quest/seraph/issues/1671), [#1672](https://github.com/seraph-quest/seraph/issues/1672)), the operator approved architectural refinement **D4**, which explicitly required a dedicated accepted grant-schema ADR before any runtime code could introduce session-scoped low-risk write grants (`SESSION_LOW_RISK`) alongside exact single-use payload approvals (`EXACT_PAYLOAD_ONCE`). Without a closed schema and explicit non-relaxation exclusions, a convenience grant could accidentally widen authority across external writes, remote provider drafts, repository edits, secret mutations, or security policy toggles.

Additionally, Seraph's chat surface needs a unified, typed governed write contract (`ConnectorWriteContract` and `ActionApprovalCard`) so that Slack (`#1310`), Microsoft 365 (`#1311`), and existing Gmail/Calendar/GitHub/Forgejo write flows present one exact inline approval card inside the single operator chat thread without creating blind approvals or duplicating legacy wrapper tables (`#1553`).

## Decision

### 1. Canonical Grant Scopes and Write Risk Tiers

All governed write operations declare a strongly typed `WriteRiskTier` and `GrantScope` (`backend/src/approval/grant_scopes.py`):

- **`WriteRiskTier`:**
  - `LOW_RISK_REVERSIBLE` (`low_risk_reversible`): strictly local, bounded, reversible workspace/draft operations that make zero external network contact and alter no security, secret, repository, or canonical memory state.
  - `EXTERNAL_MUTATION` (`external_mutation`): any operation that contacts an external provider or mutates external/shared state (Slack, Microsoft 365, Gmail, Google Calendar, GitHub, Forgejo, MCP write tools).
  - `DESTRUCTIVE` (`destructive`): any irreversible or high-impact mutation (deletes, purges, unbounded overwrites, force pushes, credential/vault writes, policy/consent/settings modifications, shell/subprocess execution).

- **`GrantScope`:**
  - `EXACT_PAYLOAD_ONCE` (`exact_payload_once`): mandatory default for all `EXTERNAL_MUTATION` and `DESTRUCTIVE` writes, and for any `LOW_RISK_REVERSIBLE` write when no active session grant exists. Binds one `ApprovalRequest` to the exact canonical SHA-256 `payload_digest` and consumes it at most once inside a writer transaction.
  - `SESSION_LOW_RISK` (`session_low_risk`): opt-in, process-local, session-scoped grant strictly restricted to the closed two-item allowlist below.

### 2. Closed Two-Item `SESSION_LOW_RISK` Allowlist

`SESSION_LOW_RISK` grants are permitted **only** for the closed `LowRiskActionKind` enum containing exactly two actions:

1. **`LOCAL_UNSENT_DRAFT` (`local_unsent_draft`):** creating or updating a local-only unsent draft record (including local `ActionApprovalCard` staging) with zero external network contact. Remote provider draft API calls (such as Gmail, Microsoft 365, or Slack server-side drafts) are **excluded** because they perform external egress and remote state mutation.
2. **`BOUNDED_LOCAL_NOTE_APPEND` (`bounded_local_note_append`):** appending bounded UTF-8 text (`1 <= bytes <= max_append_bytes`, capped at 64 KiB) to an existing or new note strictly inside an explicit operator-configured `note_vault_root` directory. Paths are canonicalized (`os.path.realpath` / `Path.resolve()`); symlink escapes, relative traversal (`..`), and targets outside `note_vault_root` fail closed.

Any action outside this closed two-item set fails closed (`GrantScope.EXACT_PAYLOAD_ONCE` required) regardless of caller flags or active session grants.

### 3. Non-Relaxation Exclusions (Mandatory `EXACT_PAYLOAD_ONCE`)

Exact payload-digest approval cards (`EXACT_PAYLOAD_ONCE`) remain strictly mandatory and **cannot** be relaxed by `SESSION_LOW_RISK`, agent discretion, or tool arguments for all of the following:

- external sends (Slack posts/replies, M365 mail/calendar writes, Gmail replies, Telegram outbound messages);
- remote provider drafts or remote provider state mutations (Gmail/M365/Slack/GitHub/Forgejo server-side drafts or mutations);
- deletes, purges, or drops;
- repository edits, commits, branches, tags, or pushes;
- Calendar, GitHub, Forgejo, Slack, and Microsoft 365 mutations;
- vault and secret reads/writes/deletes;
- consent, policy, settings, and `allow_outdated_tcb` changes;
- shell, process, or subprocess execution;
- unbounded file overwrites or writes outside the explicit note vault root;
- canonical memory, goal, and procedure mutations.

### 4. Explicit Opt-In and Automatic Expiry

- **Default off:** no `SESSION_LOW_RISK` grant exists at startup or session creation. Creating one requires explicit operator opt-in (`explicit_operator_opt_in=True`) bound to `(owner_principal_id, operator_session_id)`.
- **Process-local lifetime:** grants live solely in an in-memory, process-local store (`SessionLowRiskGrantStore`) and are never silently persisted across restarts.
- **Automatic expiry:** every `SESSION_LOW_RISK` grant expires immediately and automatically upon:
  1. explicit operator revocation (`revoke_session` / `revoke_all`);
  2. operator session end or session revocation (`end_session`); or
  3. process restart (in-memory store cleared on boot).

### 5. Canonical Governed Write Contract and Inline `ActionApprovalCard`

- `backend/src/connectors/write_contract.py` defines one canonical `ConnectorWriteContract` and `ActionApprovalCard` model carrying `card_id`, `connector_id`, `action_kind`, `risk_tier`, `grant_scope`, `recipient_summary`, `subject_or_target`, `payload_preview`, `payload_digest`, `approval_id`, `job_id`, `readback_supported`, and `reversible`.
- Native SDK connectors (`slack`, `m365`) execute `draft -> exact payload-digest approval -> send_draft -> readback_send` through `connectors/sender.py` with at-most-once intent fencing.
- Existing migrated owners (`gmail`, `google_calendar`, `github`, `forgejo`) are invoked through thin tool-level adapters that call the existing owner write contracts directly without adding a second legacy wrapper table.
- Chat tools (`draft_external_action`, `list_pending_action_cards`, `execute_approved_action`) always separate local-only drafting (zero external contact) from single-use exact-digest execution.
- Inline UI approval cards (`ActionApprovalCard` in `@seraph/pixel-ui`) render inside the single chat stream (`SanctumView`), displaying recipient, target, exact payload preview, risk tier badge, truncated digest, and explicit `Approve & Send` / `Discard` controls.

## Consequences

- **No silent authority widening:** adding a third `SESSION_LOW_RISK` action requires an explicit amending ADR, code review, and negative security tests proving non-relaxation exclusions still fail closed.
- **No blind approvals:** every external write approval requires exact SHA-256 `payload_digest` echo at both approval time (`ApprovalRepository`) and execution time (`execute_approved_action` / `connectors/sender.py`).
- **Session-bound ergonomics:** operators who opt in can stage local unsent drafts and bounded local vault note appends smoothly within one live session while restarting or revoking immediately drops the grant.
- **Zero Cordis hash churn:** Python-native connector registration (`NATIVE_CONNECTOR_PROVIDERS` and `CONNECTOR_RUNTIMES` for `slack` and `m365`) keeps frozen `runtime/cordis/profile.json` and M1 Cordis manifests untouched pending Node.js `runtime/cordis` retirement under ADR-026 D3.

## Verification

Deterministic, provider-free verification without live network or model calls requires:

1. `python3 scripts/check_docs_contract.py` and `python3 scripts/check_strategy_claims.py` pass with ADR-044 linked in the Project Constitution and implementation sidebar.
2. `backend/tests/test_s2_governed_writes_1683.py` proves:
   - `SESSION_LOW_RISK` requires explicit operator opt-in, permits only `LOCAL_UNSENT_DRAFT` and bounded `BOUNDED_LOCAL_NOTE_APPEND` inside `note_vault_root`, rejects symlink/path escapes and oversized appends, fails closed on every non-relaxation exclusion (including remote provider drafts, external sends, deletes, repo edits, settings/`allow_outdated_tcb`, vault, shell, canonical memory), and expires on revoke, session end, or store reset/restart;
   - `SlackConnectorProvider` and `M365ConnectorProvider` pass end-to-end `draft -> exact approval -> send_draft -> readback_send` on fake transports with sockets denied, and `m365_oauth_client_id` fails closed when empty;
   - `draft_external_action`, `list_pending_action_cards`, and `execute_approved_action` create local-only drafts with zero external contact, reject blind/mismatched/replayed digests, and consume exact approvals once;
   - global FastAPI `RequestValidationError` handler returns HTTP `422` with `"input"` recursively replaced by `"[REDACTED]"`;
   - `QuietHoursPolicy` and `ingest_connector_triage_items` normalize Slack, M365, and Gmail `ConnectorEvidence` rows using `get_clock()`, deferring non-urgent items until quiet hours end while passing urgent items immediately when bypass is enabled.
3. `packages/pixel-ui/src/components/ActionApprovalCard.test.tsx` proves inline rendering, digest display, exact `Approve & Send` digest submission, `Discard`, and mobile-lockout behavior in `SanctumView`.
4. `scripts/check_test_determinism.py`, `scripts/check_backend_types.py`, `test_process_state_registry.py`, and existing connector/route suites remain green.
