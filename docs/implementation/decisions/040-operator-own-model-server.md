---
id: operator-own-model-server
title: "ADR-040: The operator's own model server as a per-slot choice"
---

# ADR-040: The operator's own model server as a per-slot choice

**Status:** Accepted under [#1452](https://github.com/seraph-quest/seraph/issues/1452) on the operator's approval of 2026-12-09
(plan given to the lead in chat), effective on the independently reviewed merge to
`develop`; amended 2026-12-20 for Release 3 D2 under
[#1671](https://github.com/seraph-quest/seraph/issues/1671) and
[#1672](https://github.com/seraph-quest/seraph/issues/1672). The `#1452`
own-server slices are recorded in [Development Status](../STATUS.md); the
2026-12-20 Release 3 D2 capabilities (Setup Wizard local model pack and
`local_onnx` CPU embeddings) remain **Planned** until their implementing PRs
land on `develop`. This decision authorizes no contact with any model server and
no automatic binary/model download during implementation or acceptance (see
[Verification](#verification)).

**Tracked work:** [#1452](https://github.com/seraph-quest/seraph/issues/1452),
[#1671](https://github.com/seraph-quest/seraph/issues/1671),
[#1672](https://github.com/seraph-quest/seraph/issues/1672).

**Decision class:** Superseding provider target. Supersedes the "NEAR AI
TEE-hosted models only" clause of
[ADR-035](./035-near-tee-hosted-inference-only.md) (its Context item 1, the
"Reactivating OpenRouter or any other provider needs a superseding ADR"
sentence as it applies to this one provider, and the runtime invariant in the
[Project Constitution](../00-project-constitution.md#runtime-invariants)).
Every other ADR-035 rule for NEAR TEE slots stays in force unchanged.
[ADR-037](./037-no-local-cost-limits.md) (no Seraph cost limits),
[ADR-001](./001-inference-only-model-providers.md) (providers are inference
only) and the
[no-evals boundary](../00-project-constitution.md#no-evals-and-provider-free-implementation)
apply in full.

## Context

On 2026-12-09 the operator approved a plan to run Seraph's models on their own
OpenAI-compatible server. Their server today is a model gateway on their GPU
host, which their Mac reaches over Tailscale. It speaks OpenAI Chat
Completions, wants an API key header (any value works), and loads some models
on demand, so the first call to such a model can be slow.

ADR-035 made NEAR AI TEE-hosted models the only inference target. Seraph also
still carries inert code from the earlier local-model phase (listed under
"Retiring the old local path" below). None of it is reachable under ADR-035,
and none of it meets the endpoint, consent and accounting rules below.

The endpoint classifier (`classify_endpoint` in
`backend/src/model_fabric/selector.py`) and, before this decision, the
strict-local check in `llm_runtime.py` treat only loopback, `localhost`, link-local, RFC 1918 and
ULA addresses as local or trusted LAN. They class every hostname, and the Tailscale range `100.64.0.0/10`,
as remote. A Tailscale MagicDNS name such as the operator's GPU host is
therefore remote to both.

## Decision

### One provider per slot, chosen by the operator

Each of the `text`, `vision` and `embedding` slots is served by exactly one
provider, chosen by the operator in Settings → Model under "Where models run":

- **NEAR AI** (`near_tee`), unchanged from ADR-035; or
- **Your own server** (provider kind `own_server`): one OpenAI-compatible
  server that the operator names (including, under the **Planned** 2026-12-20
  Release 3 D2 amendment below, an explicit operator-click Setup Wizard
  loopback `llama.cpp` local model pack); or
- For the `embedding` slot only (under the **Planned** 2026-12-20 Release 3 D2
  amendment below): **Local CPU ONNX** (`local_onnx`), an opt-in, SHA-256
  verified local embedding provider with zero external egress.

The default stays NEAR AI with every slot disabled. Nothing is enabled,
downloaded, installed, probed or contacted by default, and no GPU or local model
server is a prerequisite of any Seraph host.

There is no fallback between providers, slots or models. If the chosen server
is down, unreachable or refuses a request, the request fails and the slot is
reported blocked with a plain message that links to Settings → Model (for
example "Your own server at `<host>` did not answer. Check that it is
running, or choose NEAR AI for this slot in Settings → Model."). Data never
goes to the other provider without the operator changing the slot.

Audio stays unimplemented (ADR-035 "Audio"). Every canonical route in
`backend/src/model_fabric/caller_context.py` follows its slot exactly as today
(`route_slot_for_task_class`); a route's provider is its slot's provider.

### The endpoint

The operator enters one base URL, for example `http://gpu-host:18081/v1`.

- **Shape.** `http` or `https`, a host, an optional port and a path that ends
  in `/v1` (Seraph appends `/v1` when the path is empty, and otherwise refuses
  a path that does not end in it, so `<base>/models` is always the server's
  `/v1/models`). The path is normalized; dot segments (`.`, `..`), empty
  segments (`//`), percent-encoded `/`, `\` or `.`, and any user name,
  password, query or fragment are refused. An IPv6 zone id (`%25…`) is
  refused. An IPv4-mapped IPv6 address (`::ffff:a.b.c.d`) is judged by its
  IPv4 address; NAT64 and other translated forms are refused.
- **Check before use.** An explicit, authenticated settings action ("Check
  server") resolves the host name with the system resolver and stores the
  endpoint record: the normalized base URL, scheme, host, port, the complete
  sorted set of resolved addresses, the time of the check and an
  **endpoint revision**. The revision increases whenever the base URL or the
  resolved address set changes. A re-check that finds the same addresses keeps
  the revision.
- **Allowed addresses.** Every resolved address must be loopback
  (`127.0.0.0/8`, `::1`), RFC 1918 (`10/8`, `172.16/12`, `192.168/16`), ULA
  (`fc00::/7`, which contains Tailscale's IPv6 range) or the Tailscale range
  `100.64.0.0/10`. If any resolved address is outside these ranges the check
  fails and nothing is stored. Link-local (including `169.254.169.254`),
  unspecified, multicast and every public address are refused. A public address
  is therefore never reachable, whatever the scheme. Tailscale's own service
  addresses, `100.100.100.100` and `fd7a:115c:a1e0::53` (MagicDNS and the local
  Tailscale API), are refused (the agent network allow-list in
  `backend/src/execution/agent_network_allowlist.py` already refuses
  `100.100.100.100`). On loopback, the
  ports Seraph itself uses are refused: `RESERVED_PORTS` plus the configured
  backend and frontend ports, as that module combines them.
- **Scheme.** Plain `http` is accepted only because every pinned address is
  one of the private or Tailscale addresses above. `https` is always accepted
  and verifies the certificate against the entered host name.
- **Pinning.** Each request goes only to the stored scheme, host and port, and
  connects to the first stored address (IPv4 before IPv6, then in sorted
  order). The HTTP client is built like the NEAR client
  (`backend/src/model_fabric/near_client.py`): `trust_env=False` (no proxy or
  netrc from the environment), no redirects, identity encoding, byte-capped
  reads and duplicate-key JSON rejection. The `Host` header (and, for `https`,
  the TLS server name) is the entered host name.
- **Address changes.** Before each request Seraph resolves the host name again
  (a local resolver lookup; the server itself is not contacted). If the
  resolved set differs from the stored set, or the name no longer resolves,
  the request is refused before contact and the slot is blocked with
  `own_server_address_changed` ("The address of `<host>` changed since you
  checked it. Check the server again in Settings → Model.") until the operator
  re-checks. Seraph re-pins only on that explicit check; it never follows a
  new address silently. A base URL with an IP literal is not resolved, so it
  has no address-change check: the address is the pin.
- **Scope of the trust.** The global endpoint classification is not widened:
  `classify_endpoint` keeps classing `100.64.0.0/10` and host names as
  remote. (The strict-local check in `llm_runtime.py` went away with the
  legacy local path; see "Retiring the old local path".) Only this one operator-entered,
  checked and pinned endpoint is trusted, and only for the `own_server`
  provider kind.

"Check server" and "Test" use only this pinned client. They never use the
generic capability-check HTTP client in `backend/src/api/model_fabric_settings.py`,
which does not pin or cap. "Check server" reads no model and sends no operator
content, so like the NEAR catalog check it does not go through the broker or
the ledger.

Settings GET and PUT stay local and never contact the server. There is no
background contact with the server: no startup probe, no periodic check, no
catalog refresh. The server is contacted only by the operator's "Check
server" and "Test" clicks and by real requests of a ready slot.

### API key

Optional. When the operator supplies one it is stored write-only in the vault under
`own_server_api_key` (referenced as `vault:own_server_api_key`, like NEAR's
`near_api_key`), shown only as a short fingerprint, and sent only
as `Authorization: Bearer <key>` to the pinned endpoint. There is no
environment or cross-provider fallback: the NEAR key is never sent to the
operator's server and this key is never sent to NEAR. The credential binding in
`_credential_destination_reason` binds the `own_server` key to the
`own_server` provider kind and the checked host and port, and refuses it for
any other destination. Without a key no `Authorization` header is sent.

### Models

"Check server" also reads `GET <base>/models` (no inference, no operator
content) and stores the listed model ids with the endpoint record. A model the
server lists as not loaded ("parked") is still listed and selectable. The
operator picks one model per slot from that list. Seraph keeps no allowlist for
this provider: the operator owns the server and its models. Server-supplied
text is bounded before it is stored or shown: at most 256 model ids, each at
most 256 characters of printable ASCII without whitespace; other entries are
dropped and counted. The response model name recorded in receipts follows the
same rule.

A slot's model must be in the list of the latest successful check. A failed
later check does not withdraw the earlier list; a successful check that no
longer lists the slot's model blocks the slot with
`own_server_model_not_listed` until the operator picks another model or the
server lists it again.

Per slot the operator also sets the input bound (`max_input_tokens`), the
output bound, the timeout and, for text, an optional temperature. Requests over
the input bound are rejected before contact, as for NEAR. Because a parked
model can take minutes to load, the slot timeout may be set up to 600 seconds;
the request still never outlives its caller's own deadline. The shared broker
runs one request at a time across all providers on shipped `develop`, so while a
slow request waits for a model to load, every other inference request (NEAR chat
included) waits behind it. Settings says this next to the timeout, and suggests
loading the model with "Test" before relying on the slot. (Under the **Planned**
2026-12-20 [ADR-002](./002-one-gpu-serial-priority-scheduling.md) D1 amendment,
single-GPU local servers keep `max_inflight=1` under `SERIAL_LOCAL_GPU` with
cooperative preemption of background jobs for interactive work, while remote
HTTPS slots may use `CONCURRENT_REMOTE` under the same shared broker.)

The request body is the OpenAI-compatible one the NEAR adapter builds, without
the NEAR-only parts: no `x-no-aliasing` header and no billing readback. The
response must name a model; Seraph records it but does not refuse a different
name, because many servers report a path or alias. Reasoning fields are never
answer text, exactly as for NEAR.

### Test

"Test" makes one real request to the slot's model, only when the operator
clicks it, with fixed test content (no operator data), through the existing
capability-check endpoint, the shared broker and the ledger, but over the
pinned own-server client. It reports in
plain language whether the server answered, how long it took and, for the
embedding slot, the vector dimension. The first call to a parked model may be
slow; Settings says so.

A passing Test is not required before the text or vision slot dispatches. It
is required once for the embedding slot, because the measured dimension keys
the vector namespace. Like the NEAR setup gate after the 2026-11-14 amendment
of ADR-035, a Test result never expires by age; it is bound to the endpoint
revision, the slot's model and its profile hash, and is needed again only when
one of those changes.

Callers that need tools, streaming or structured output keep asking for them.
For this provider Seraph does not gate those capabilities on a proof: the
server either serves them or the request fails visibly. The vision slot uses
strictly validated prompt JSON unless a passing structured-output check exists
for its exact profile.

### Accounting

The shared admission broker applies unchanged: on shipped `develop`, one
in-flight request across all providers (and under the **Planned** 2026-12-20
[ADR-002](./002-one-gpu-serial-priority-scheduling.md) D1 amendment,
`SERIAL_LOCAL_GPU` with `max_inflight=1` and cooperative preemption for
single-GPU local servers, plus `CONCURRENT_REMOTE` bounded concurrency for
remote HTTPS slots under the same single broker), chat before background work,
original deadlines, cancellation, idempotency and one request record per call in
the existing ledger. Receipts and the inference ledger record each `own_server`
call at zero cost with the pricing basis "operator's own server, no charge".
There is no new queue, lane, budget or ledger, and no Seraph-side cost or rate
limit (ADR-037). A contact error is a failed request, not an unknown liability: no
charge can be owed.

### Consent and the honest label

Each slot served by the operator's server needs its own revision-bound purpose
consent, published through the existing ADR-024 / ADR-035 protocol. The
consent is bound to the provider (`own_server`), the endpoint revision and the
slot's model. Changing the provider of a slot, re-checking to a new endpoint
revision or picking another model withdraws the slot's consent; the operator
grants it again. Global revoke covers this provider too.

The label says what happens, not what it hopes:

- `http`: "Your own server — text is sent unencrypted to `<host>`."
- `https`: "Your own server — text is sent over HTTPS to `<host>`."

For the vision slot "text" reads "screenshots"; for embeddings, "memory text".
Settings and receipts never call this provider private, local-only,
confidential, a TEE or verified. Seraph cannot see what the server does with
the data it receives.

### Settings

Settings → Model owns the "Where models run" choice per slot (NEAR AI or Your
own server, plus **Planned** Release 3 D2 `local_onnx` for the `embedding` slot
and the opt-in Setup Wizard local model pack over `own_server`) and every
own-server control: the base URL, the optional API key, "Check server" (lists
the models), a per-slot model picker, "Test", and plain status and blocked
messages. The NEAR slot editors keep their current place and controls; a slot
set to Your own server or `local_onnx` shows no NEAR controls there.

### Embeddings

The vector namespace stays keyed by provider, model and measured dimension
and schema version (`EmbeddingMetadata.namespace` in
`backend/src/memory/embedder.py`). For this provider the provider part also
carries the endpoint revision, which only ever increases for the workspace
(deleting the endpoint record and adding it again never reuses a revision), so a re-check that points the name at another
machine, or a changed base URL, starts a new namespace. Switching the
embedding slot's provider, server or model therefore targets a new namespace;
vectors of another namespace are never queried with it. Seraph cannot detect
new weights served under the same model id on the same endpoint; the
operator re-indexes after such a change. Existing memories are re-indexed into
the new namespace by the existing re-index job
(`backend/src/memory/near_embedding_reindex.py`, generalized to the slot's
provider). As today the operator starts it from Settings, with its
memory-egress consent naming the new destination. It never starts by itself.
The job is checkpointed, resumable, cancellable and runs at background
priority on the shared broker. Until the namespace is complete, recall uses clearly labelled
lexical search, as today.

### Retiring the old local path

These are removed (PR 5), so `own_server` is the only shipped path to an
operator-run OpenAI-compatible model server (the **Planned** Release 3 D2
amendment below adds an explicit operator-click Setup Wizard `llama.cpp` pack
served over the same `own_server` loopback contract and an opt-in `local_onnx`
CPU embedding provider, without reviving any retired env-driven local path):

- the env-driven local profiles in `backend/src/llm_runtime.py`
  (`local-ollama`, `local-gemma-*`, the VLM wrapper chat base) and their
  settings (`LOCAL_MODEL`, `LOCAL_LLM_API_BASE`, `LOCAL_RUNTIME_PATHS`, the
  `SERAPH_VLM_*` and local-runtime settings);
- `backend/src/local_runtime_profiles.py`,
  `backend/src/local_runtime_profile_verifier.py` and their status surfaces
  (`local_runtime_profile_statuses` in `backend/src/api/settings.py`, the
  local-gemma labels in `backend/src/app.py`);
- the `local`/`ollama` provider kinds and local contracts in
  `backend/src/model_fabric/contracts.py` and the selector, and the
  `LOCAL_LLM_API_KEY` / `SERAPH_VLM_API_KEY` credential binding in
  `_credential_destination_reason`.

`litellm` is not only a local transport: the smolagents wrapper
(`FallbackLiteLLMModel`) and `completion_with_fallback_sync` import it. This
decision does not remove the package. It removes, or makes unreachable, every
ungoverned `litellm.completion` call (today `completion_with_fallback_sync`
calls it directly when there is no governed context, for its primary and its
fallback targets), so the wrapper only hands requests to the NEAR and
own-server adapters. The dispatch inventory test proves that no
`litellm.completion` call site is left. Leftover environment values are ignored with a logged
notice; they never create a route. The trust-boundary docs that describe the
strict-local gate (`docs/implementation/01-trust-boundaries.md` and its
enforcement coverage record) are updated in the same change.

### Amendment 2026-12-20 (Release 3 D2: Setup Wizard local model pack and local CPU ONNX embeddings, #1671, #1672 — Planned)

On 2026-12-20 the operator approved extending ADR-040 with two strictly opt-in
local capabilities, both **Planned** until their implementing PRs land on
`develop`. Neither capability revives the retired env-driven local path
(`RETIRED_LOCAL_MODEL_ENV_NAMES`, `local`/`ollama` kinds, VLM wrapper, or
ungoverned `litellm.completion`), and neither alters the default posture: NEAR
AI remains the default provider with every slot disabled, and there is zero
silent fallback between providers, slots, or models.

#### (a) Explicit, opt-in Setup Wizard local model pack

- **Scope and installation:** The Setup Wizard may offer an explicit, opt-in
  local model pack consisting of a `llama.cpp` server binary and a small
  quantized model served on `127.0.0.1` (bound to a non-reserved loopback port
  outside Seraph's own ports). Installation and download occur **only on
  explicit operator click** inside the Setup Wizard — never automatically at
  startup, never during tests, and never as an install or host prerequisite.
- **Provenance, transport, and hygiene:** Both the `llama.cpp` binary/bundle
  and model weights are **checksum-pinned**, with expected SHA-256 digests
  sourced strictly from reviewed Seraph source/manifests (never fetched from
  the download host); any digest mismatch fails closed and refuses launch.
  Downloads use HTTPS to allowlisted origins only, with `trust_env=False`, no
  redirects, strict byte caps, and **zero ambient credentials** (no environment
  API keys, proxy credentials, or cross-provider secret reuse). The pack uses
  **zero custom kernels** and **zero startup probing** (no automatic port scan,
  background health probe, or unsolicited server discovery).
- **Process lifecycle and binding:** The managed `llama.cpp` child process MUST
  bind `--host 127.0.0.1` only (never `0.0.0.0` or `::`), on a non-reserved
  loopback port. Seraph owns the child lifecycle and enforces clean termination,
  pipe closure, and process reaping on stop, uninstall, or backend shutdown
  (zero orphan processes).
- **Runtime governance:** Once explicitly installed and started by the operator,
  the pack runs behind the same governed `own_server` loopback pinned-client
  contract: explicit slot selection and consent, honest loopback server label,
  zero-cost `no_charge` receipts, and admission through the single shared broker
  (`SERIAL_LOCAL_GPU` under [ADR-002](./002-one-gpu-serial-priority-scheduling.md)).
  If the local pack is stopped, uninstalled, or fails, the slot reports a plain
  blocked state and never falls back silently to NEAR AI or another slot/model.

#### (b) Opt-in local CPU ONNX embedding provider (`local_onnx`)

- **Closed allowlist, provenance, and verified bundle:** Adds a governed
  embedding-slot provider kind `local_onnx` serving models strictly from a
  **closed allowlist** of small CPU-runnable ONNX embedding models. Every
  bundle (model weights, tokenizer, and manifest metadata) must pass **SHA-256
  verification** against digests pinned in reviewed Seraph source/manifests
  (never fetched from the download host) before loading. Downloads use HTTPS to
  allowlisted origins only, with `trust_env=False`, no redirects, strict byte
  caps, and zero ambient credentials.
- **Zero external egress, zero automatic download, and explicit consent:**
  Embedding inference runs locally on CPU with **zero external network egress**,
  off the GPU mutex and outside remote inference admission (ADR-002 D1). Bundle
  acquisition happens **only on explicit operator opt-in/click** — never
  automatically on boot, never on first memory write, and never during tests.
  Activating `local_onnx` requires explicit slot-enablement consent bound to
  provider `local_onnx` and the selected canonical model.
- **Namespace isolation, dimension validation, and re-indexing:** Before
  indexing, Seraph validates the runtime output vector dimension against the
  allowlist specification and binds vectors to a **dimension-keyed LanceDB
  namespace** scoped to provider `local_onnx`, canonical model id, validated
  vector dimension, and schema version. Vectors from another provider, model,
  or dimension namespace are never queried. Switching to or from `local_onnx`
  reuses the existing operator-started, checkpointed, resumable, cancellable
  re-index job; receipts record zero cost (`no_charge`).
- **Distinction between uninstalled/disabled and tamper/integrity failure:**
  When `local_onnx` is **uninstalled, disabled, or its namespace is
  incomplete**, memory recall degrades cleanly to clearly labelled local
  **lexical FTS5** search without error loops and with zero silent fallback to
  NEAR AI or `own_server` embeddings. In contrast, a **SHA-256 mismatch,
  tampered artifact, or unallowlisted bundle** MUST fail closed and surface a
  visible blocked/tamper error in settings and status — it must **never**
  silently masquerade as `"uninstalled"`.

### What does not change

- NEAR TEE slots keep every ADR-035 rule: closed allowlist, catalog check,
  `x-no-aliasing`, model echo, billing readback and the honest TEE label (with
  attestation verification tracked separately under proposed
  [ADR-042](./042-near-deployment-attestation.md)).
- NEAR AI stays the default with every slot disabled; nothing is downloaded,
  installed, enabled, or probed automatically.
- Zero silent fallback between providers, slots, or models.
- The env-driven legacy local path (`RETIRED_LOCAL_MODEL_ENV_NAMES`,
  `local`/`ollama` kinds, VLM wrapper, ungoverned `litellm.completion`) remains
  retired.
- `near_text` (ADR-025) is unchanged.
- OpenRouter stays retired. This decision reactivates no other provider.
- Seraph applies no cost limit (ADR-037).

### Implementation notes (PR 2, backend text slot)

- The endpoint record and its model list are stored beside the provider
  policy, in `own-server-endpoint.json` in the workspace, not in the policy
  file. "Check server" therefore never republishes the provider policy or
  changes its revision (NEAR catalog receipts stay bound to it); the check is
  still bound to the configuration revision like the NEAR catalog check. The
  policy keeps the highest endpoint revision a save has seen, so a deleted
  record never lets a revision repeat. A request that finds another address
  set marks the record, and the slot stays blocked with
  `own_server_address_changed` until the next check.
- A Test is never required for the text slot, so PR 2 stores no Test result;
  the own-server profile carries the endpoint revision, so its profile hash
  changes with it for the embedding Test in PR 4.
- A "Check server" of an address that is not the saved one is kept as a
  separate candidate record (`own-server-endpoint-candidate.json`), so a
  working saved slot keeps its record until the save; the save promotes the
  candidate. Every check advances the endpoint revision floor.
- The Work verticals (planning, Work Board proposals, Mail, Calendar,
  research, guardian opportunities) and repository repair reach the text slot
  through the shared vertical helper, which picks the NEAR TEE or own-server
  adapter by the slot's provider. Tests against the fake own server cover
  planning, Work Board proposals, Mail drafts (including a failure, which
  blocks the card under its `own_server_*` code), research children and one
  full repository-repair generation; Calendar meeting prep and guardian
  opportunities share the same helper and failure handling but have no
  own-server journey test yet. Repository repair consents to the exact
  own-server body and target (base URL and slot profile), sends exactly that
  body, and its code-egress consent names the own server and its host.
- A saved key belongs to the scheme, host and port it was entered for; a save
  that changes any of them without a new key drops the stored key.
- Own-server receipts use the cost kind `no_charge` (zero, with the pricing
  basis "operator's own server, no charge"), not an estimate.

### Implementation notes (PR 4, vision and embedding slots)

- Vision and embedding are implemented own-server slots. The embedding slot
  has no temperature and an optional batch size (1 to 64 inputs per
  `/embeddings` request, default 16); the vision slot sends one image per
  request as a base64 data URL.
- Test results are kept in `own-server-tests.json` in the workspace (cache
  state, beside the endpoint record): the embedding Test's measured dimension
  and the vision structured-output check's outcome, each bound to the slot's
  profile hash, endpoint revision and model. They never expire by age. A
  restored workspace has none, so the embedding slot asks for its Test again.
  Only a passing embedding Test replaces the stored one: a later Test that
  fails (server down, timeout, a bad answer) keeps the last pass, so memory
  search stays on in the same namespace. A structured-output check counts as
  failing only when the server's parsed answer does not follow the schema; a
  contact or transport failure leaves the mode as it was.
- The embedding slot is blocked with `own_server_embedding_test_required`
  until a passing Test exists for its current binding. The consent gate and
  the Test gate are separate: the Test itself only needs consent.
- The namespace provider part is `own_server:r<endpoint revision>`; with the
  model, the measured dimension and the schema version it keys the LanceDB
  table. A namespace of another revision, model, dimension or provider is
  never queried; recall is lexical until the current namespace is complete.
- The re-index job keeps its route
  (`/api/settings/model-fabric/near-tee/embedding-reindex`, now provider
  neutral in behaviour) and its job kind. With the embedding slot on the own
  server its status carries `provider: "own_server"` and a `destination`
  (host, port and endpoint revision, with the honest label). A start must
  repeat that destination as `memory_egress_destination`; a missing one is
  refused with `own_server_memory_egress_destination_required`, a stale one
  with `own_server_memory_egress_destination_changed`. The destination is
  recorded in the job's declared authority (`own_server_embedding_egress`).
  An own-server run reports its own reasons (`own_server_reindex_*`,
  `own_server_index_*`) and nothing it shows names NEAR; NEAR's codes are
  unchanged. The NEAR path is unchanged.
- Screen analysis keeps one choice, "the vision slot": a stored `near_tee` or
  `own_server` both analyse on the vision slot, and the route follows the
  slot's provider. With no passing structured-output check of the exact
  vision profile, requests use the prompt's strict JSON and Seraph validates
  the answer; a later failing check switches back to prompt JSON. A failed
  request fails the analysis; there is no fallback to NEAR.
- `/api/runtime/status` (`model_fabric.own_server`) and the settings payload
  report every own-server slot with its plain state, Test result
  (`test`, `test_required`) and, for vision, `structured_output.mode`.

### Implementation notes (PR 5, retiring the old local path)

- `completion_with_fallback_sync` and `FallbackLiteLLMModel.generate` refuse a
  request without a governed request context before any contact, with the
  reason `no_governed_route`. The four ungoverned call sites (the direct
  `litellm.completion` primary and fallback, and the wrapper's primary and
  fallback `generate`) are deleted; the governed HTTP adapter is the only
  transport. The dispatch inventory test asserts that no `litellm.*` or
  model-wrapper `generate` site remains. The refusal does not depend on the
  retired `openrouter_provider_only` flag, and the wrapper's inherited
  `generate_stream` (a direct LiteLLM stream) refuses the same way.
- The multipart `vlm_analyze_file` adapter and its capability canary are
  removed; a profile naming it has no transport endpoint and is rejected as
  an unsupported adapter. The `local_first` policy intent is removed.
- The multi-target ordering in the wrapper (policy guardrails, health
  reroute, live feedback, routing log) is kept: NEAR TEE and own-server
  contexts return before it runs, and with OpenRouter retired every target it
  orders is denied by the selector. It stays only for the retired OpenRouter
  path's pinned regression tests and goes with that path.
- The `local`/`ollama` provider kinds leave the selector's supported kinds and
  the credential map, so a leftover profile of that kind is excluded with
  `provider_family_excluded`, and a configured payload of that kind is not
  loaded. Only NEAR TEE and own-server slot profiles can be active.
- Deleted: `local_runtime_profiles.py`, `local_runtime_profile_verifier.py`,
  `agent/prompt_compaction.py` (local-only prompt budgeting),
  `scripts/verify_local_gemma_profiles.py`,
  `scripts/diagnose_gpu_vlm_route.py`, the strict-local inference gate and
  `local_runtime_only`, the local-gemma profiles and the artifact-storage
  `local_runtime` block. `vlm_runtime.py` is a stub with a fixed `retired`
  status (`local_vlm_retired`) that reads no settings.
- The settings fields are removed. `config.settings.RETIRED_LOCAL_MODEL_ENV_NAMES`
  lists the retired names; `log_retired_local_model_env` (in
  `model_fabric/retirement.py`) logs one warning per name still set in the
  environment or the settings dotenv file, never its value. The production
  preflight lists them under `ignored_retired_env` and never fails on them;
  the launcher, Compose and the production env example no longer pin them.
- Settings → Diagnostics drops the local runtime card and the screenshot
  folder's VLM runtime and reach rows.
- After the app-startup move (#1461): the provider worker calls
  `log_retired_local_model_env` at startup (it never raises, so it cannot
  block startup); the local-gemma runtime labels leave `app.py`;
  `settings.local_model` is removed; and the `SERAPH_VLM_MODE` selector and
  the deleted proof summary's owner leave the runtime inventory.

## Verification

**The no-model rule stays.** Workers, tests and acceptance never call a model,
including the operator's own server. Implementation tests use
`httpx.MockTransport` or a fake server started inside the test on loopback,
and an injected resolver; any other host or a real DNS lookup fails the test.
The operator makes the first real call from Settings after merge.

Required tests:

- a MagicDNS-style name that resolves to a `100.x` address is accepted and
  pinned;
- a name that resolves to a public address (alone or among private ones) is
  refused, and nothing is stored;
- link-local, Tailscale service addresses, Seraph's own loopback ports, zone
  ids, dot segments and encoded separators in the base URL are refused, and an
  IPv4-mapped IPv6 address is judged by its IPv4 address;
- an address that changes after the check blocks the slot with
  `own_server_address_changed` and nothing is sent;
- `http` to a public address is refused;
- a server that is down fails the request with no fallback to NEAR or another
  slot;
- `GET /models` lists a parked model;
- receipts and ledger rows record zero cost;
- the credential binding refuses the own-server key for any other destination
  and the NEAR key for the own server;
- switching the embedding provider or model targets a new namespace and recall
  stays lexical until the re-index completes;
- the dispatch inventory and the other line-pinned inventories account for
  the new transport;
- **Release 3 D2 Setup Wizard local model pack (Planned):** offline tests prove
  SHA-256 digests come from reviewed Seraph source/manifests and refuse
  tampered binaries or weights, download transport enforces allowlisted HTTPS
  origins, `trust_env=False`, no redirects, strict byte caps, and zero ambient
  credentials, zero startup probing occurs when uninstalled or stopped, zero
  custom kernels are used, `llama.cpp` binds `--host 127.0.0.1` only excluding
  Seraph's reserved ports, child processes are cleanly terminated with closed
  pipes and reaped on stop/uninstall/shutdown (zero orphans), installation
  triggers only on explicit operator action, and a stopped/failed pack blocks
  visibly with zero silent fallback to NEAR AI;
- **Release 3 D2 `local_onnx` CPU embedding provider (Planned):** offline tests
  with local fixtures prove closed allowlist enforcement, reviewed-manifest
  SHA-256 verification and allowlisted-HTTPS/`trust_env=False`/no-redirect/byte-capped
  download rules, explicit slot-enablement consent, dimension validation
  against the allowlist/runtime output before indexing, zero external network
  egress during load/embed, zero automatic download when uninstalled, LanceDB
  dimension-keyed `local_onnx` namespace isolation from `near_tee` and
  `own_server` namespaces, clean lexical FTS5 fallback when uninstalled or
  disabled, and a visible fail-closed blocked/tamper error (never masquerading
  as `"uninstalled"`) on SHA-256 mismatch or unallowlisted/tampered bundles,
  with zero silent fallback to another embedding provider.

Docs: both docs scripts, docs typecheck and build, path and link checks and an
independent critic review of this ADR.

## Consequences

- The operator can keep text, vision and embeddings on hardware they control,
  slot by slot, at no per-request cost.
- Over plain `http`, prompts, screenshots, memory text and the API key cross
  the operator's network unencrypted (Tailscale encrypts its own tunnel;
  Seraph does not claim that). The label says so.
- Pinning checks addresses, not machines. A private address names whatever
  machine holds it on the network the Seraph host is on: a laptop that roams
  to another network, an IP-literal base URL, or a name that resolves to the
  same private address elsewhere would send requests to a stranger.
  `100.64.0.0/10` is also ordinary carrier-grade NAT space outside Tailscale.
  Settings therefore recommends `https` or a Tailscale name for a host that
  moves between networks.
- On shipped `develop` (where the shared broker enforces `max_inflight=1`
  across all providers), a slow request (a parked model loading) holds the one
  shared inference slot and delays every other request, NEAR chat included, up
  to the slot timeout. Under the **Planned** 2026-12-20
  [ADR-002](./002-one-gpu-serial-priority-scheduling.md) D1 amendment,
  `SERIAL_LOCAL_GPU` excludes only local GPU slots and cooperatively preempts
  active background jobs for interactive requests, so `CONCURRENT_REMOTE`
  slots are not blocked by local parked-model loads.
- A server that is down blocks its slots. There is no automatic switch to
  NEAR; the operator switches in Settings.
- A changed address blocks the slot until the operator checks again. This is a
  one-time gate keyed to a real change, not a time-based expiry.
- Seraph's endpoint classification stays narrow; the trust in a Tailscale
  address is scoped to this one checked endpoint.
- Embedding switches cost a re-index; recall is lexical until it finishes. A
  re-check that finds new addresses (for example after a DHCP change) is a new
  endpoint revision and also needs a full re-index.
- Under the **Planned** Release 3 D2 amendment, operators who want a guided
  loopback model setup or offline CPU embeddings can opt in explicitly without
  configuring external servers or sending memory text over the network, while
  CPU-only hosts that decline both keep zero local downloads, zero startup
  probing, and clean lexical FTS5 recall.

## Inspected sources

- `develop` @ `6bbe5f93`: `backend/src/model_fabric/{configuration,selector,retirement,near_client,near_tee,near_tee_embeddings,caller_context}.py`,
  `backend/src/llm_runtime.py` (legacy local profiles, strict-local check,
  NEAR TEE dispatch), `backend/src/memory/{embedder,near_embedding_reindex}.py`.
- ADR-035 and its amendments, ADR-037, the Project Constitution.
- The operator's plan as approved on 2026-12-09.
