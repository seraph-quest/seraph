---
title: "ADR-002: One-GPU Serial Priority Scheduling"
---

# ADR-002: One-GPU Serial Priority Scheduling

**Status:** Accepted (amended 2026-12-20 under [#1671](https://github.com/seraph-quest/seraph/issues/1671) and [#1672](https://github.com/seraph-quest/seraph/issues/1672); Release 3 D1 runtime changes are **Planned** until their implementing PRs land on `develop`; [Development Status](../STATUS.md) owns shipped behavior).

**Tracked work:** [#1671](https://github.com/seraph-quest/seraph/issues/1671), [#1672](https://github.com/seraph-quest/seraph/issues/1672).

**Decision class:** Target architecture (amended for dual local-GPU and remote-HTTPS admission modes).

## Context

When running inference against one physical GPU (such as a single-GPU local model
server under [ADR-040](./040-operator-own-model-server.md)), pretending GPU
inference is parallel creates contention, unpredictable latency, and starvation.
On a single local GPU, however, holding the slot non-preemptively for a long
background or scheduled job can also stall an interactive chat turn until that
background call completes.

Conversely, remote HTTPS inference slots (such as NEAR AI TEE-hosted models
under [ADR-035](./035-near-tee-hosted-inference-only.md)) do not share one local
physical GPU. Enforcing a blanket `max_inflight=1` across remote HTTPS slots
artificially serializes independent interactive turns and background jobs behind
network round-trip latency while offering no local-GPU protection.

On 2026-12-20 (Release 3 D1, [#1671](https://github.com/seraph-quest/seraph/issues/1671),
[#1672](https://github.com/seraph-quest/seraph/issues/1672)), the operator
approved amending this decision so the single shared admission broker enforces
hardware-appropriate concurrency per mode while preserving priority ordering,
durable request records, and failure isolation.

## Decision

All model-inference work enters **one shared priority-aware admission broker**
with original deadlines, cancellation, idempotency, durable request records,
witnessed spend recording (with no Seraph-side cost limit per
[ADR-037](./037-no-local-cost-limits.md)), and anti-starvation rules. No feature
or provider may create a parallel inference lane or bypass the broker.

### Baseline single-GPU serial rule (shipped)

On a single-GPU target, at most one GPU job is active (`max_inflight=1`). After
it finishes, the broker selects the highest-priority ready job. Interactive work
outranks scheduled and background work, and background screenshot analysis fills
otherwise idle capacity. Bounded CPU preparation and a small feeder window are
allowed only when they do not violate serial GPU execution or priority
selection. On current `develop`, this `max_inflight=1` bound applies across all
providers until the Release 3 D1 implementation slices land.

### Amendment 2026-12-20 (Release 3 D1: #1671, #1672 — Planned)

The single shared admission broker supports two explicit scheduling modes,
selected by the active slot's **provider/endpoint execution class** (not by URL
scheme) rather than creating a separate queue or lane:

- **`near_tee` → `CONCURRENT_REMOTE`:** remote HTTPS TEE slots default to
  `max_inflight=4`, `interactive_reserve=1`.
- **`own_server` (whether `http` or `https` over loopback, LAN, or Tailscale) →
  `SERIAL_LOCAL_GPU`:** single-GPU operator-run servers default to
  `max_inflight=1` with cooperative preemption unless explicitly configured
  otherwise by the operator.
- **`local_onnx` CPU embeddings ([ADR-040](./040-operator-own-model-server.md)
  D2, Planned):** run locally on CPU off the GPU mutex and outside remote
  inference admission.

Mode contracts and cross-mode isolation:

1. **Single-GPU local model servers (`SERIAL_LOCAL_GPU`):**
   - Preserve `max_inflight=1` mutual exclusion so at most one inference request
     occupies the local GPU at a time.
   - Add **cooperative preemption** of an active background or scheduled job when
     an interactive request arrives. Preemption signals cancellation cleanly at
     the transport/request boundary, preserves durable cancellation and
     accounting receipts (including any contacted or uncertain settlement state,
     never erasing liability or silently replaying an uncertain effect), and
     admits the interactive request once the local slot releases. A preempted
     background job stays cancelled/deferred (subject to bounded caller retry
     and non-starvation aging — never an infinite silent re-queue).
   - Retain explicit anti-starvation bounds so preempted background/scheduled
     jobs make eventual progress rather than cycling indefinitely.
2. **Remote HTTPS inference slots (`CONCURRENT_REMOTE`):**
   - Authorize bounded concurrency for remote HTTPS inference slots under the
     **same single shared admission broker**: configurable `max_inflight` in the
     range `1..8`, default `4`, with `interactive_reserve` default `1` so at
     least one slot of in-flight capacity stays reserved for interactive work
     and background concurrency cannot starve interactive turns.
   - Pin the strict cross-field configuration invariant
     `0 <= interactive_reserve < max_inflight` (`interactive_reserve == 0` when
     `max_inflight == 1`). Configurations violating this invariant — including
     `max_inflight=1, interactive_reserve=1` — are rejected fail-closed so
     background work can never be permanently starved.
   - Preserve priority ordering (interactive before scheduled and background),
     original caller deadlines, cancellation, idempotency, and durable request
     records per call.
   - Enforce **per-slot uncertain/blocked isolation**: an uncertain settlement,
     blocked route, or transport failure on one slot or provider isolates that
     slot without wedging unrelated healthy slots or bypassing broker admission.
3. **Mixed-mode exclusion:**
   - A `SERIAL_LOCAL_GPU` operation excludes only other `SERIAL_LOCAL_GPU`
     operations; it does not block `CONCURRENT_REMOTE` slots.
   - `interactive_reserve` partitions strictly within the `CONCURRENT_REMOTE`
     pool.

Runtime implementation of both `SERIAL_LOCAL_GPU` cooperative preemption and
`CONCURRENT_REMOTE` bounded concurrency is **Planned** under
[#1671](https://github.com/seraph-quest/seraph/issues/1671) until its
implementing PRs land on `develop`.

## Consequences

- Queue position, active jobs, scheduling mode (`SERIAL_LOCAL_GPU` or
  `CONCURRENT_REMOTE`), configured `max_inflight` / `interactive_reserve`,
  priority, age, preemption receipts, and per-slot degraded/blocked state must
  be visible to the operator.
- Accepted work needs bounded retries, cancellation, durable preemption
  accounting, and non-starvation rules; cooperative preemption must never drop a
  contacted request's ledger record or mask an uncertain outcome.
- Separate feature queues may expose domain state but cannot bypass the single
  shared broker or introduce per-plugin/per-provider admission lanes.
- Per-slot isolation prevents one misbehaving or blocked slot from wedging
  unrelated healthy remote slots while keeping zero silent fallback between
  providers, slots, or models.

## Verification

All tests run with intercepted/mocked inference transports and zero live model
calls (per the [no-evals and provider-free boundary](../00-project-constitution.md#no-evals-and-provider-free-implementation)):

- **`SERIAL_LOCAL_GPU`:** prove `max_inflight=1` mutual exclusion, next-ready
  priority, cooperative preemption of an active background/scheduled job by an
  arriving interactive request with durable cancellation and accounting
  receipts, preempted job remaining cancelled/deferred (bounded caller retry /
  non-starvation aging, never infinite silent re-queue), eventual background
  progress, and anti-starvation.
- **`CONCURRENT_REMOTE`:** prove configurable `max_inflight` bounds (`1..8`,
  default `4`, invalid bounds rejected), strict cross-field invariant
  `0 <= interactive_reserve < max_inflight` (`interactive_reserve == 0` when
  `max_inflight == 1`, explicitly rejecting `max_inflight=1, interactive_reserve=1`),
  `interactive_reserve` (default `1`) protecting interactive requests under
  saturated background load strictly within the `CONCURRENT_REMOTE` pool,
  priority ordering through the single shared broker, durable per-call request
  records, and per-slot uncertain/blocked isolation without stalling healthy
  slots.
- **Execution-class mapping and mixed-mode exclusion:** prove `near_tee` maps
  to `CONCURRENT_REMOTE`, `own_server` over both `http` and `https`
  (loopback/LAN/Tailscale) defaults to `SERIAL_LOCAL_GPU`, a `SERIAL_LOCAL_GPU`
  operation excludes only other `SERIAL_LOCAL_GPU` operations without blocking
  `CONCURRENT_REMOTE` slots, and `local_onnx` CPU embeddings run off the GPU
  mutex and outside remote inference admission.
- **Operator visibility:** runtime status and queue inspection surfaces must
  truthfully expose active/queued work, effective mode, and degraded/blocked
  state.
