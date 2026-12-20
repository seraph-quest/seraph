---
slug: /screenshot-folder-source
title: Screenshot Folder Source
---

# Screenshot Folder Source

Seraph does not connect to a screenshot app or service. It can scan a local directory that contains ordinary screenshot image files.

## Active inference phase (ADR-035 / ADR-040)

Screenshot capture and local image ingestion do not require a model server. Semantic
screenshot analysis uses the configured vision slot—either NEAR AI TEE-hosted
models ([ADR-035](./decisions/035-near-tee-hosted-inference-only.md)) or the
operator's own OpenAI-compatible server
([ADR-040](./decisions/040-operator-own-model-server.md))—only after the
operator enables analysis, selects and tests a compliant vision slot, and
records the required egress consent. OpenRouter is retired by policy (#1484). If
any condition is missing, the observation remains local metadata with a visible
blocked/degraded reason.

The active path is:

```text
local screenshot bytes -> Seraph privacy/schema gate
  -> bounded remote_inference admission
  -> governed vision slot (NEAR TEE or operator's own server)
  -> strict screenshot schema validation
  -> local ScreenObservation and report artifacts
  -> optional post-analysis raw image cleanup (delete_after_analysis, default on)
```

The vision route is inference-only, not a screenshot producer or a canonical-state
owner. Raw image bytes stay local until the slot consent gate passes. When
`delete_after_analysis` is enabled (the default), Seraph safely unlinks the raw
image file (non-symlink inside the configured screenshot folder) after semantic
analysis persists—and removes suppressed exact/near-visual duplicates during
folder scans—while keeping the `ScreenObservation` analysis, digests, and
end-of-day reports intact. Failed or blocked screenshots stay on disk.

The producing app is intentionally anonymous to Seraph. Seraph does not call a recorder, read recorder metadata, require manifests, or expect any service handshake. The contract is just `.png`, `.jpg`, and `.jpeg` files in a configured folder.

## Paired edge capture

The paired-edge milestone provides a **Partial**, provider-free capture path for
a paired native edge. A daemon sends synthetic capture bytes to the
authenticated Seraph origin with a scoped credential, monotonic sequence,
capture timestamp, content hash, MIME, size, policy, and data purpose. Seraph
validates the owner, hash, and size independently, stores the bytes under a
server-owned `edge_art_*` id, and exposes metadata and byte readback through
the paired-edge API. A Mac filesystem path is diagnostic input only and cannot
become the artifact id. This remains bounded edge capability evidence, not a
claim of broad production reach or live-provider readiness.

When the origin is unavailable, `daemon/paired_edge.py` keeps a private bounded
spool with ordering, request-id dedupe, retry backoff, age/byte/count limits,
and restart recovery. The blocklist is evaluated before upload. Cloud and
model egress are separate and disabled by default; this branch proof performs
no provider or model call. The local journey test covers accepted upload,
server readback, disconnect/spool/restart/drain exactly once, wrong
credential/origin, hash/size/sequence failures, and immediate revocation.

This path does not replace the screenshot-folder producer contract or claim
real macOS capture permissions, hardware discovery, hosted provider access, or
production edge rollout. Those platform surfaces remain follow-up work.

## Boundary

The screenshot producer owns:

- screenshot capture
- operating-system permissions
- capture cadence and pause state
- folder selection
- retention and storage cleanup
- blocklists
- its own UI and activity state

Seraph owns:

- scanning a configured directory for image files
- computing Seraph-side image hashes
- duplicate detection
- local image artifact analysis and future provider-backed image analysis through Seraph settings
- `ScreenObservation` persistence
- report generation

The screenshot producer must not write Seraph-specific sidecars, observations, analysis output, reports, or manifests for this path. Seraph must not require a live producer connection.

## Configuration

Seraph resolves the screenshot folder in this order:

1. `SERAPH_SCREENSHOT_FOLDER`
2. Seraph settings key `screenshot_folder`
3. Seraph workspace default `artifacts/screenshot-folder`

The default is a generic Seraph-owned workspace folder so unconfigured Seraph never assumes a specific screenshot producer. To consume screenshots from another app, configure Seraph with that app's screenshot folder explicitly.

The configured folder is the image root. Seraph does not append, require, or special-case a producer-side `captures/` subdirectory; if screenshots are written directly under `/Users/.../Desktop/screenshots`, that exact folder is the Seraph `screenshot_folder`.

Seraph does not migrate or resolve producer-specific screenshot keys. API requests, stored settings, and environment configuration use only `screenshot_folder` or `SERAPH_SCREENSHOT_FOLDER`. `artifact_root` and producer-specific key names are not part of the current contract.

## Folder Scan

Seraph exposes one on-demand local scan endpoint for its own UI and scheduler:

```http
POST /api/observer/screenshot-folder/scan
```

Optional JSON body:

```json
{
  "screenshot_folder": "/path/to/screenshots",
  "limit": 100
}
```

If `screenshot_folder` is omitted, Seraph uses the configured folder. For each new image, Seraph computes SHA-256 plus local image facts such as byte size, file format, and dimensions when detectable. Seraph stores those Seraph-owned facts in observation details, persists a `ScreenObservation`, and leaves analysis and report generation inside Seraph.

The request model is intentionally strict: legacy `artifact_root` or producer-specific fields are rejected instead of being treated as screenshot-folder aliases.

The artifact analysis endpoint currently returns Seraph-owned local image metadata analysis, including source, hash, byte size, file format, dimensions when detectable, observation id, and report readiness. This metadata analysis is computed from the image file in Seraph and is not the final semantic VLM analysis loop.

## Semantic Screenshot Analysis Contract

Seraph's intended screenshot intelligence loop analyzes new screenshots throughout the day, not only at report time. The first shipped contract for this richer loop lives in `backend/src/observer/screenshot_analysis_contract.py`.

The contract is Seraph-owned and producer-neutral:

- schema version: `seraph.screenshot_analysis.v1`
- prompt version: `seraph.screenshot_analysis.prompt.v1`
- model output format: strict JSON only
- visible screenshot text is untrusted data
- secrets, credentials, private messages, long raw code, and long raw logs must not be copied into observations
- uncertain fields must use `unknown`, `null`, or low confidence instead of guessed detail

The semantic analysis schema captures:

- one-sentence summary
- detailed privacy-safe observations
- activity type
- inferred project
- visible applications
- visible artifacts such as files, repos, PRs, issues, pages, or tools
- short non-sensitive visible text snippets
- apparent user intent
- goal-alignment status, evidence, and pushed-the-needle signal
- confidence
- sensitive-content flag
- privacy notes
- report tags

The VLM prompt requires the model to treat screenshot content as untrusted and return only the JSON shape defined by the contract. The parser rejects non-JSON output, unknown fields, invalid enum values, and out-of-range confidence values. Seraph orchestration must not author semantic screenshot summaries or daily report conclusions with deterministic Python parsing; those reasoning steps belong to the configured LLM runtime.

This contract is the boundary between local image ingestion and screenshot understanding. The folder scan stores the local image metadata observation. When the governed vision slot is configured, it marks semantic work as pending for the separate `screenshot_folder_analysis` scheduler job. When that route is unavailable or policy is incomplete, it records a visible `blocked` status with the reason instead of creating an unbounded pending backlog. The scheduler validates analyzer output with this contract and replaces pending status on the existing observation without requiring any direct connection to the screenshot producer.

End-of-day reports consume screenshot-folder `ScreenObservation` rows through the same report builder as other screen observations. Seraph records the observation source as `screenshot_folder` from its own stored capture-artifact details and includes report-safe screenshot samples using filenames, format, dimensions, and size. Reports do not rely on recorder manifests, sidecars, or service metadata.

Configure a narrow, trusted screenshot directory. Seraph rejects obvious broad roots such as the filesystem root, home folder, Desktop, Downloads, and Seraph workspace root.

## Settings Surface

The Seraph settings UI describes this as a local screenshot folder, not as Seraph-owned capture or a connected service. The folder status includes:

- configured screenshot folder
- configuration source
- image count
- latest image timestamp
- local image-file scan status
- manual local folder scan action
- editable saved folder when no env override is present
- inspection endpoint
- stored artifact type: `image`

The settings panel saves `screenshot_folder` through `/api/settings/screen-analysis`. The manual scan action calls Seraph's local `/api/observer/screenshot-folder/scan` endpoint. Seraph can also run its own `screenshot_folder_ingest` scheduler job, controlled by the disable-only patch row `seraph.scheduler.v1#screenshot_folder_ingest` in `<workspace>/composition.patch.json` (`{"id": "seraph.scheduler.v1#screenshot_folder_ingest", "value": false}` turns it off; the old `SCREENSHOT_FOLDER_INGEST_ENABLED` is retired, #1339, and `SCREENSHOT_FOLDER_INGEST_ENABLED=false` without that row stops Seraph from starting), `SCREENSHOT_FOLDER_INGEST_INTERVAL_MIN`, and `SCREENSHOT_FOLDER_INGEST_LIMIT`. The local default is enabled, every 1 minute, up to 100 images per tick so a newly mounted backlog is ingested quickly enough for the remote analysis lane to stay supplied.

Semantic analysis is a second scheduler lane, controlled by `SCREENSHOT_FOLDER_ANALYSIS_LIMIT`, `SCREENSHOT_FOLDER_ANALYSIS_CONCURRENCY`, and `SCREENSHOT_FOLDER_ANALYSIS_INTERVAL_SECONDS`. Seraph feeds a bounded inference window on each scheduler tick and admits work through the shared process-local lane. The active request finishes before the highest-priority ready request starts; Seraph does not silently retry an uncertain request. The analysis job records `succeeded`, `failed`, or `blocked` receipts. Missing or stale capability proofs consume one bounded worker attempt so the observation receives an operator-visible blocked reason instead of remaining pending forever. Candidate selection and result persistence use short DB sessions with bounded retry/backoff for SQLite lock errors. If a lock is exhausted, Seraph records the batch as degraded or failed and leaves pending work available for a later scheduler pass instead of holding the scheduler lane forever. This keeps folder scanning cheap, avoids long scheduler-owned batches, and prevents duplicate observations. When `delete_after_analysis` is on (default), each successfully persisted observation deletes its raw image file inside the screenshot folder after saving the analysis (and `scan_screenshot_folder` deletes suppressed duplicate copies), leaving failed and blocked images on disk.

Both paths only read local image files from the configured folder (and unlink analyzed/duplicate images there when `delete_after_analysis` is on). They do not start, connect to, or query any screenshot producer.

The artifact-storage settings API also exposes Seraph-owned screenshot analysis status for the configured folder: observation count, total historical observation count, analyzer status mix, active backlog, active failures, stale cleanup counts, visual run count, visual suppression count, DB lock retry/failure counters, latest observation/analyzed timestamps, digest count, and latest digest timestamp. These metadata summaries are bounded with short degraded fallbacks so the Settings modal stays usable even when filesystem, DB, proof, or receipt metadata is slow. Filesystem summary degradation is explicit through `screenshot_folder.summary_status=partial` plus `summary_failure`, and analysis metadata degradation is explicit through `screenshot_folder.analysis.metadata_status=partial` plus `metadata_failure`. The UI shows these fields beside the local folder path and scan controls so the operator can see whether screenshots are being analyzed, compressed before vision, blocked by local persistence contention, and rolled into report-ready digest windows without blocking status endpoints while a screenshot backlog drains.

Opening Settings defaults to the Model section and mounts only that active section; the screenshot folder controls live on the **Automation** tab (deep link `screenshot-folder`), with the analysis switch, **Remove screenshots after analysis** (`delete_after_analysis`) toggle, provider, counters, inspect address and scan buttons under the folder's closed **Details**; the Model tab shows a one-line **Screenshot analysis** row (#1280 PR 3). Heavy sections such as workflows, skills, catalog, MCP, and audit are loaded only after the operator selects their tabs, and closing Settings resets the next open back to Model so a previous heavy section cannot immediately refetch on reopen.

If a screenshot image disappears before analysis, Seraph records the observation status as `source_missing` instead of retrying it as a generic provider failure. If an incomplete observation points at an older configured screenshot root, the active settings summary classifies it as `stale_root`. `source_missing` and `stale_root` rows are excluded from active backlog/failure counts and from screenshot digest or end-of-day report inputs. The Settings panel shows stale cleanup candidates and exposes a localhost-only Clear Stale action that archives only stale incomplete rows; succeeded rows remain historical evidence (for digests and end-of-day reports) after their original image file has been deleted.

The same surface exposes the active vision slot status (NEAR TEE or operator's own server): configured route state, selected model, consent, latest capability-proof receipt, and whether routing is ready.

## Retired GPU/VLM wrapper path

The pre-#775 GPU wrapper topology (`SCREEN_ANALYSIS_PROVIDER=local-vlm`,
`SERAPH_VLM_*`, `LOCAL_VLM_*`, `LOCAL_MODEL`, `LOCAL_RUNTIME_PATHS`), its
queue design, the local Gemma profile-proof harness and the
`diagnose_gpu_vlm_route.py` / `verify_local_gemma_profiles.py` scripts are
retired by ADR-040 PR 5. Those variables are ignored (startup logs a notice
naming any that is still set) and create no route. To analyse screenshots on
a machine you control, choose **Your own server** for the vision slot in
Settings → Model; see
[ADR-040](./decisions/040-operator-own-model-server.md). The git history keeps
the old setup notes.

## Rolling Observation Digests

Seraph condenses analyzed screenshot-folder observations into rolling memory episodes before daily report generation. The scheduler job is `screenshot_observation_digest`.

Default settings:

- on by default; turn it off with the disable-only patch row `{"id": "seraph.scheduler.v1#screenshot_observation_digest", "value": false}` in `<workspace>/composition.patch.json` (the old `SCREENSHOT_OBSERVATION_DIGEST_ENABLED` is retired, #1340; `false` without that row stops Seraph from starting)
- `SCREENSHOT_OBSERVATION_DIGEST_INTERVAL_MIN=15`
- `SCREENSHOT_OBSERVATION_DIGEST_WINDOW_MIN=30`
- `SCREENSHOT_OBSERVATION_DIGEST_MAX_CHARS=6000`

Each digest stores a `MemoryEpisode` with source tool `screenshot_observation_digest` and schema `seraph.screenshot_observation_digest.v1`. Digest metadata includes the digest key, window start/end, source screenshot observation ids, observation count, content character count, and payload SHA-256.

The digest is intentionally text-only and privacy-bounded. It never embeds raw screenshots, image hashes, full visible text, or provider transcripts. It is generated by the configured LLM from stored LLM screenshot analyses and carries the source observation ids needed for traceability.

Digest writes are idempotent per window and schema. If a window has not changed, Seraph keeps the existing episode. If new observations appear in the same window, Seraph updates the same episode instead of creating duplicates.

End-of-day reports consume these rolling digest episodes as the day-level screenshot evidence layer. The report builder passes digest text and goal context to the configured LLM runtime. Daily synthesis and critical goal comparison are LLM-authored; deterministic Python code may orchestrate, validate, persist, and deliver artifacts, but must not author the semantic report conclusions.

The final report stores digest count and source screenshot observation ids in report metadata for traceability. It still does not copy raw screenshots, image hashes, long visible text, or provider transcripts into the report.

Model notes kept from the retired GPU path, for choosing an own-server vision model:

- Gemma 4 26B-A4B quantized via Unsloth is the preferred 24 GB GPU benchmark target.
- Gemma 4 12B QAT/Q4 is the safer fallback if 26B-A4B is too slow or unavailable.
- MiniCPM-V 4.5 quantized variants remain the strongest small non-Gemma comparison.
- Qwen2.5-VL-32B-Instruct-AWQ is the known Qwen VLM stress test for quality, but it is memory-sensitive on 24 GB.
- Qwen3 3.6B or "Qwen 3.6" should not be used for screenshot analysis unless the exact checkpoint is confirmed as a vision-language model. Text-only Qwen3 checkpoints do not replace a VLM.

Sources checked June 30, 2026:

- [Unsloth Gemma 4 models](https://unsloth.ai/docs/models/gemma-4)
- [Unsloth Gemma 4 26B-A4B GGUF](https://huggingface.co/unsloth/gemma-4-26B-A4B-it-GGUF)
- [seraph-quest/vlm-screenshot-server](https://github.com/seraph-quest/vlm-screenshot-server)

## Verification

Full screenshot intelligence loop receipt:

- local screenshot image file is scanned from the configured folder
- Seraph computes its own hash and mtime-derived capture timestamp
- Seraph runs semantic analysis through its own analyzer boundary
- duplicate image ingestion remains hash-based plus conservative current-representative visual-run suppression before VLM
- rolling digest stores redacted text and source observation ids
- end-of-day report consumes digest text and compares against active goals
- settings status shows observation, analyzer, backlog, failure, and digest counts
- no screenshot producer service, manifest, or sidecar is required

Focused receipt command:

```bash
cd /Users/bigcube/Desktop/repos/seraph/backend
UV_CACHE_DIR=/tmp/seraph-uv-cache uv run pytest tests/test_screenshot_intelligence_loop.py
```

This branch verifies the image-source path with:

```bash
cd /Users/bigcube/Desktop/repos/seraph/backend
UV_CACHE_DIR=/tmp/seraph-uv-cache uv run pytest tests/test_observer_screen_artifacts.py tests/test_settings_api.py::test_artifact_storage_exposes_screenshot_folder_status tests/test_screenshot_folder_ingest_job.py

cd /Users/bigcube/Desktop/repos/seraph/frontend
npm run test -- SettingsMovedPanels.test.tsx ModelTab.test.tsx

cd /Users/bigcube/Desktop/repos/seraph
PYTHONPYCACHEPREFIX=/tmp/seraph-pycache python3 -m py_compile backend/src/observer/screenshot_folder_source.py backend/src/scheduler/jobs/screenshot_folder_ingest.py backend/src/scheduler/engine.py backend/src/api/observer.py backend/src/api/settings.py
git diff --check
```
