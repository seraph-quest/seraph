---
id: repository-restart-recovery-by-kernel-proof
title: "ADR-043: Repository restart recovery by kernel proof"
---

# ADR-043: Repository Restart Recovery By Kernel Proof

**Status:** Proposed for [#1063](https://github.com/seraph-quest/seraph/issues/1063). The active contract remains [ADR-030](./030-bounded-iterative-repository-work.md) and [ADR-032](./032-repository-crash-recovery-evidence.md): non-boot-orphan and live-producer recovery on `POST /api/workflows/repo-repair/{job_id}/source-recovery` stays fail-closed (HTTP 503), while boot orphans delegate to `RepoRestartReconciler` (`backend/src/api/workflows.py:359-386`, `backend/src/api/work_board.py`). This proposal moves to Accepted only once slice 7 (publication restart), slice 8 (managed full-service `seraph-host` crash/restart receipt), and the spec-vs-implementation deltas below are resolved.

**Tracked work:** [#1063](https://github.com/seraph-quest/seraph/issues/1063) (split from #1009). Delivery is eight small pull requests; the checklist lives on the issue.

**Decision class:** Amending decision. On adoption it supersedes, for restart recovery only, ADR-032's clock-based acceptance (the `durability.json` attestation, whose observations are clock readings taken after the fact), its same-boot host binding, and its recovery commitment as a recovery prerequisite. ADR-030's bounds, Stop semantics and partial-result rules, ADR-032's v4 grammar for live admissions, and every existing limit stay in force unchanged.

## Context

On `develop`, a backend crash during a repository iteration leaves the Root `running`. The lane and the running repository Task stay held, and `POST …/source-recovery` returns 503. Most of the evidence needed for recovery is already on disk: the execution intent, the producer registration, the signed `completion.json` (whose cleanup proof is a subreaper `waitpid` ending in `ECHILD`), and the lane flock the producer inherits.

Recovery is blocked by its acceptance gates, not by missing data. They require the same boot, compare clock-based deadlines, require `durability.json`, require the pid to be absent without a start-identity check, and require the original session. They define no proof for a producer that died without writing a completion.

The previous attempt (about 10k lines, never shipped) did not converge for six reasons: a same-user-adversary threat model, clock-based evidence, in-memory witnesses rebuilt from full-row digests, coupling to the original session, all-or-nothing acceptance, and a bespoke managed harness.

## Decision

### Threat model

Recovery defends against crashes, `SIGKILL`, OOM kills, container death, host reboot, pid reuse, torn or partial writes, and a database restored from a backup older than the files on disk.

It does **not** defend the journal against a same-user process that rewrites the SQLite database or the private producer artifacts. ADR-030 and ADR-032 already concede this (`isolation_claim=none`, "not hostile-host clock attestation"). No evidence protocol meets that bar.

### Principles

1. **Recovery never executes.** It may adopt a result the original producer already recorded, remove a worktree whose writers are proven gone, settle request records to `unknown`, release the lane and drive an already requested Stop. It never re-runs a command, model request or remote write.
2. **Liveness comes from kernel facts; authority comes from the journal.** Releasing the lane depends only on process proofs. Adopting a result depends only on evidence validity.
3. **No clock is evidence.** Existing limits (the 900 s bound, cutoffs, approval expiry) stay and still deny new effects. They never decide what happened in the past. The recovery modules are listed in `CLOCK_SEAM_MODULES` (`scripts/check_test_determinism.py`), so the ratchet enforces this.
4. **"Orphaned by restart" is an event, not an age:** a Root that, when this backend booted, had an execution intent and no recorded result, a model call without a response, or a Stop without a terminal. It is computed once at boot, before this process launches anything, and held on the service instance (`record_boot_orphans`). Every same-boot behaviour and every existing 503 stays as it is.
5. **Reuse the existing grammar and writers.** No new inventory version, journal identity, table or `*_v5`.

### Proofs

Implemented in `backend/src/execution/process_gone.py`. Producer facts come from the committed registration `repository:producer:<i>`: `ready.pid`, `ready.start_identity`, `ready.boot_id`, `native_host_binding.pid_namespace`, `guard_path`, `ready.guard_identity`. Without a registration only the workspace lane file is used.

**The producer is gone** on any one of:

| Kind | Kernel fact |
| --- | --- |
| `boot_changed` | The current boot session differs from the recorded one (also covers a workspace moved to another host). |
| `lane_released` | This process acquires `LOCK_EX\|LOCK_NB` on the lane lock file whose `(st_dev, st_ino)` equals the recorded guard identity. flock follows the open file description. Its only holders are the backend that launched the producer (gone after a restart) and the producer, which inherits it and keeps it until the kernel closes it at process exit (`child_main` does not close it). Repository commands never inherit it. So a free lane proves the producer has exited, also when no pid can be observed (a backend restarted in another pid namespace). As a defence, a recorded pid that is still provably running wins and the lane is given back. The acquired lane is kept by the caller. |
| `pid_absent` | In the recorded pid namespace, `pidfd_open(pid)` fails with `ESRCH`. |
| `pid_start_mismatch` | In the recorded pid namespace, the start identity read after `pidfd_open` differs from the record (pid reuse), and `/proc/self/fdinfo/<pidfd>` confirms the pidfd names the recorded pid. A `/proc` mounted from another pid namespace shows another number there, and then nothing read from `/proc` counts. |
| `pid_exited` | The pidfd opened on that pid is readable: the process it names has exited. A zombie counts; exit already closed its descriptors. |

**The producer is alive** when the pidfd is open in the recorded namespace, the start identity matches and the pidfd is not readable, with the recorded lane busy. The caller then waits on the pidfd exit event (`loop.add_reader`), with no timer, poll or back-off. An operator Stop signals through that same pidfd.

Anything else is **unproven** with a plain reason (`guard_replaced`, `lane_busy_unexplained`, `lane_unavailable`, `guard_unrecognised`, `no_process_facts`, `lane_not_checked`, `platform`). Off Linux there is no producer and the answer is always `platform`.

`observe` takes a lane mode. `retain` (the reconciler) keeps an acquired lane. `probe` opens the lock file read-only and takes and drops the flock, writing nothing. `skip` (read-only displays) never touches the lane: only the boot and pid proofs apply, a provably running pid is alive on the pid proof alone, and anything else is `lane_not_checked`.

**Why the guard is no longer closed early.** Before slice 3, `child_main`'s `finally` closed the guard descriptor, so the lane could be free while the producer was still tearing down; `lane_released` then needed a pid check, which is not possible from another pid namespace. Now the kernel releases the flock only at process exit, which happens before the zombie state. Commands must not inherit the descriptor and do not: `run_command`, the Node supervisor and the Python worker all use `Popen` with the default `close_fds=True`, and bwrap is started the same way. A command holding it could keep the lane busy forever, or `LOCK_UN` it for every holder while the producer still runs. The proof therefore covers the producer only; its descendants are covered by the next rule. No test depended on the early close: while the backend lives it holds the same description, so the lane stays locked either way.

**Descendant commands are gone** (needed only when commands may have run) on any one of: a completion that verifies with `process_cleanup.oracle == "linux_subreaper_waitpid_echild"` and `cleanup_proven`; an isolated admission together with a producer-gone proof (`bwrap --die-with-parent` is the pid-namespace init); or `boot_changed`. An admission is isolated when its `admission.json`, bound by the registration's admission digest, carries an `isolation` spec: the producer activates it before any command and fails closed if it cannot.

### Never evidence

- Elapsed time, lease expiry or deadlines.
- A pid being present (it may have been reused).
- `kill(pid, 0)`.
- A pid absent in a different pid namespace.
- The absence of a registration alone, without the dispatch-marker rule below.
- The age of any operator session.
- `process_reap.kill_then_reap`'s `kill_delivered_unreaped`, `repo_supervisor.cleanup`'s `cleanup_proven: False`, or any timeout.

### Dispatch marker

The producer writes a signed, write-once `dispatch.json` over `{registration_digest, ready_digest, nonce}` and fsyncs its directory after it validates the backend's acknowledgement and before any command can start. New admissions carry `original_producer.dispatch_marker = "dispatch.json"`. `dispatch_marker_state(directory, admission)` answers `absent`, `present` or `unknown`. It is `absent` only for an admission that asked for the marker, in a trusted, readable directory with the recorded identity, with no `dispatch.json` entry. A pre-marker admission, an unreadable or replaced directory, or any error is `unknown`, never `absent`. Any entry, valid or not, is `present`.

An absent marker together with a producer-gone proof means **zero commands ran only for isolated admissions**: bwrap mounts only the stage, so an isolated command cannot see the producer directory. A command without isolation runs as the backend user and could delete the file, so for those admissions an absent marker proves nothing. A marker that is present, even one that cannot be verified, means **possibly dispatched**.

Without a registration no command can have started, whatever the isolation: the producer waits for the acknowledgement, which follows the registration commit, before it reads the token. That database fact closes the iteration as `not_dispatched` unless a marker is present (a database restored from an older backup) or the marker could not be read while the producer directory exists.

The review of slice 2 asked for a database record "first command authorized", written before the first command acknowledgement, so that a registered producer without isolation could also be classified. That needs a new journal identity, and principle 5 rules that out: the repository inventory is sealed per Root, v4 with three iterations is already at 49 of the 50 fixed ids, and the authorization transaction re-checks the protected rows byte for byte. Until the operator decides that grammar change, a registered producer without isolation whose marker is absent keeps the existing behaviour: held until a reboot proves its commands gone (D2). The residual case is narrow: a database restored from a backup taken before the registration, with a command that deleted its own marker.

### Clock-free completion verification for restart

`verify_completion_for_restart` keeps every check of `verify_completion`: identity, signature, output digests, directory identity, and the signed body's own finished-before-deadline values (they compare values recorded inside the signed body, never the current time, and a real producer refuses to sign a late body). It also binds the registration's admission and ready digests. It drops only the `durability.json` requirement. The live path and its checks are unchanged. A valid result found after a cutoff or after a reboot is evidence of what happened; the existing limits still Stop the Root, so it never yields success after a limit.

### Classification of an orphaned iteration

Facts: F1 execution intent; F2 registration; F3 `cleanup` + `readback` recorded; F4 marker (`absent`, `present`, `unknown`); F5 completion (`valid`, `invalid`, `absent`) under the restart verifier; F6 isolated; F7 stage present; M `callback-start` without `response`.

| Condition (first match wins) | Outcome |
| --- | --- |
| M and not F1 | Close without result (`model_call_interrupted`); settle the request record `unknown` |
| not F1 | No action: awaiting approval resumes as-is |
| F3 | Resume through the existing decision table; lane re-acquired by proof |
| Producer alive | Await the pidfd exit event, then classify again |
| Producer not proven gone | Blocked (`lane_busy_unexplained`) |
| F5 valid | Adopt through the existing `repository:cleanup`/`readback` writer, then the decision table |
| F5 invalid | Close without result (`evidence_invalid`) if descendants are gone, else blocked |
| No registration (marker not present), or F4 absent for an isolated admission | Close without result (`not_dispatched`) |
| Descendants gone | Close without result (`interrupted_confined` when isolated, else `lost_after_reboot`) |
| Otherwise | Blocked (`commands_unproven_outside_sandbox`); classified again at the next boot |

A recorded Stop with no open execution resumes and completes that Stop. `classify` in `backend/src/workflows/repo_restart_recovery.py` is this table as a pure function; `gather_facts` reads the facts and writes nothing. Each outcome carries a plain `restart_*` reason code.

Until the reconciler lands, a boot orphan's operator projection uses only existing states: a provably running producer (pidfd, not an in-memory callback) is `pending_original_producer`, everything else stays `held_unknown`, each with its `restart_*` reason. The projection never touches the lane. Any Root that is not a boot orphan is projected exactly as before.

The decision table after resume or adoption is the one already in `_reconcile_original_repository_cleanup`: a recorded stop-intent completes Stop; a reached automatic limit Stops; `succeeded` finalizes; `failed` with iterations left prepares the next one (continuation still needs the existing session-bound consent); `failed` with none left Stops with `iterations_exhausted`; `held_partial` is Stop-only.

"Close without result" leaves the Root `running` with that iteration closed by a `repository:physical-cleanup:v1` record, written after the stage is removed. The existing Stop then terminalizes the Root, native child, parent and Task and releases the lane. Recovery never uses `_quarantine_original_uncertainty`.

### Retained journal grammar

No new journal identity, inventory version or table:

| Effect | Record |
| --- | --- |
| Adopted result | Existing `repository:cleanup:<i>` + `repository:readback:<i>`, one transaction |
| Iteration closed without result | `repository:physical-cleanup:v1` (slot reserved since inventory v3, unused until now) |
| Lane release | Existing `repo-repair-execution-release` |
| Root terminal | Existing `stop-intent`, then `terminal` |
| Publication remote write | Existing effect intent then GET readback; never replayed |

The `repository.physical_cleanup.v1` payload (at most 16 KiB, no time field as evidence): `{schema, iteration_id, registration_digest|null, classification ∈ {model_call_interrupted, not_dispatched, interrupted_confined, lost_after_reboot, evidence_invalid}, producer_gone:{kind}, descendants_gone:{kind}|null, dispatch_marker ∈ {absent, present, unknown}, completion ∈ {absent, invalid:<code>}, stage:{identity, removed:true}, effects ∈ {none, confined_to_stage, unknown_outside_sandbox}, recorded_by:"restart_reconciler"}`.

Every write is one SQLite transaction with a CAS on Root `revision` and `fencing_token`. Running again after a crash at any point either finds the record or classifies again from unchanged facts. A cleanup artifact no committed record references is not evidence and is restaged.

### Triggers

Once at boot (inside the repository startup fence, before the dispatcher admits work), the pidfd exit event, the operator's reconcile action, and the next boot. No timers, polling or back-off.

### Product decisions

Decided by the lead on 2026-12-14 on the design's recommendations. The operator can overrule any of them.

| # | Decision |
| --- | --- |
| D1 | Any current authenticated session of the owning principal may run the two closing actions on boot orphans after the original session has expired. New execution keeps the existing session-bound approval. |
| D2 | Unsandboxed commands whose producer died without a completion keep the lane and Task held until a reboot proves death. No operator "I checked" override in #1063. |
| D3 | A valid result found after restart is adopted as evidence even if it is found after the cutoff or after a reboot (its signed body still has to show it finished before its own recorded deadlines). The existing limits then Stop the Root, so a late discovery never yields success. |
| D4 | An approval consumed with no command run closes the iteration without a result (Stop-only). It is never re-executed under the consumed approval; the retry is a new task. |
| D5 | Downtime counts against the 900 s bound and the cutoff. No authority or budget is renewed. |
| D6 | The boot reconciler performs closing effects (adopt, remove the worktree, hand back the lane, complete requested Stops) without a click, as `close_expired_repository_roots` already does. |
| D7 | An interrupted publication local commit fails with "nothing was sent to GitHub"; the retry is a new publication with fresh approval, never an automatic re-run. |

## Consequences

- Recovery after a reboot becomes possible; a reboot is the strongest death proof.
- A reused pid no longer blocks forever, and a live pid is never mistaken for the producer without its start identity.
- A producer that died without a completion has a defined outcome: closed when no command ran, closed when its commands were sandboxed or the host rebooted, otherwise blocked with a plain remedy ("restart the computer").
- Blocked work keeps the lane. Nothing is released on a guess.
- The dormant ADR-032 recovery-commitment and durability code stays until a separate reviewed retirement.
- SQLite runs without an explicit `synchronous` pragma, so commit durability across power loss depends on the build default. The marker rule ("present means possibly dispatched") keeps the design safe either way; the effective value is to be recorded at connect time.

## Verification

- Slice 1: `backend/tests/test_process_gone.py` exercises each proof against real child processes (lane holder alive; killed and reaped gives `lane_released` with the lane kept; wrong recorded start gives `pid_start_mismatch`; injected boot gives `boot_changed`; replaced lock inode gives `Unproven`; `ESRCH` counts only in the recorded namespace; a zombie gives `pid_exited`; `watch_exit` resolves on a real kill) and checks that the classifier takes no clock input.
- Slice 2: dispatch marker present at the first command message, absent when the parent closes before the acknowledgement; the restart verifier accepts a completion without `durability.json`, still refuses a body signed after its own cutoffs, and rejects signature, digest, directory-identity, admission and registration tampering; a planted marker stops the producer before any command and a wrong `dispatch_marker` value is refused before READY; existing live-path assertions unchanged.
- Slice 3: `backend/tests/test_repo_restart_recovery.py` has one table row per crash point of the design (rows 1 to 11, 15 and 16; publication rows 12 to 14 belong to slice 7) through the pure classifier, the dispatch-marker rule for isolated and unisolated admissions, `gather_facts` against real producer directories on Linux, and same-boot projections unchanged. `backend/tests/test_process_gone.py` adds the lane modes, the fdinfo pid confirmation, and the producer keeping its guard until it exits.
- Adoption to Accepted needs the managed crash/restart receipt of slice 8.
- **Linux kernel-proof module/process test receipt (2026-12-31, `jupyter`, `d5a378c8eea1ded91cec7a36807beb608a58a910`):** `Linux 7.0.0-48-generic x86_64`, Python `3.12.8` (`bubblewrap 0.11.1` installed on host; not directly invoked by these tests), disposable worktree: `uv run pytest --no-cov -v -rs tests/test_process_gone.py tests/test_repo_restart_recovery.py tests/test_repo_restart_reconciler.py` -> **68 passed, 0 failed, 0 skipped** (`11.45s`). Covers `process_gone.observe` (`pidfd_open`, `fdinfo`, `SIGKILL`/zombie/reap `lane_released`, `watch_exit`, `boot_changed`, replaced lock inode), `dispatch.json` + pure classifier + `gather_facts` against real Linux child/producer processes, and unit/delegation tests of `RepoRestartReconciler` with mocked `observe_producer` (plus legacy-route `503`/`200`). Zero live inference, zero evals, `hangar.service` invariant (`inactive`, `MainPID=0`).
- **Remaining before `Accepted` (keeps `#1063` open):** publication restart (slice 7, rows 12–14), live full-service `seraph-host` `SIGKILL` + restart under an active repo task (slice 8), direct `bwrap` + `POST /api/work-board/tasks/{task_id}/source-recovery` HTTP `409` E2E verification, skipped boundary tests (`test_repo_source_public_recovery_boundaries.py`, `test_repo_source_reconcile_candidate.py`), and reconciling `repo_restart_reconciler.py` with ADR-043's closing/stage-removal contract (direct `status="failed"` without `stop-intent`/`terminal`/`repo-repair-execution-release` and pre-commit `_stage_remover` inside `BEGIN IMMEDIATE`).
