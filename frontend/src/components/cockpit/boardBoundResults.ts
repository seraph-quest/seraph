// Board-bound workflow evidence and verified result normalisation (#1516).
// Moved verbatim from CockpitView.tsx; behaviour is unchanged.
import type { WorkBoardReceiptReference } from "../../types";
import type { ArtifactRecord, WorkflowRunRecord } from "./inspector";
import type { RelatedSources } from "../../lib/connectionSync";
import type { PartialArtifactInspectionBinding } from "./partialArtifactInspection";
import { validateCalendarResultPreview } from "../../lib/calendar";
import { normalizeWorkflowRun } from "./cockpitViewShared";
/**
 * A board evidence run is deliberately kept separate from the generic workflow
 * index.  The bound API returns the small durable-job projection; this adapter
 * gives the existing inspector the fields it can render without importing
 * inputs, private results, or an unscoped workflow record.
 */
export const BOARD_BOUND_WORKFLOW = Symbol("seraph.board-bound-workflow");
export type BoardBoundWorkflowRun = WorkflowRunRecord & {
  [BOARD_BOUND_WORKFLOW]: true;
};

export const BROWSER_RESULT_ARTIFACT_TYPE = "browser_public_task_result" as const;
export const BROWSER_RESULT_MAX_BYTES = 64 * 1024;
export const BROWSER_RESULT_MAX_EXTRACTS = 8;
export const BROWSER_RESULT_MAX_CHECKS = 72;
export const BROWSER_RESULT_CHECK_KINDS = new Set([
  "url_host",
  "url_path_prefix",
  "text_contains",
  "text_sha256",
]);
export const BROWSER_RESULT_ATTRIBUTES = new Set([
  "href",
  "title",
  "aria-label",
  "alt",
  "datetime",
  "src",
]);

export const CALENDAR_RESULT_ARTIFACT_TYPE = "calendar_meeting_prep_result" as const;

export interface BoardCalendarResultPreview {
  related_sources?: RelatedSources;
  schema_version: 1;
  capability_id: "calendar.meeting-prep.v1";
  artifact_id: string;
  readback_id: string;
  file_path: string;
  content_sha256: string;
  event_key: string;
  event_revision: string;
  summary: string;
  agenda: string[];
  questions: string[];
  risks: string[];
  preparation_steps: string[];
}

export interface BoardBrowserResultExtract {
  action_index: number;
  kind: "extract";
  attribute: string | null;
  selector_digest: string;
  value: string;
}

export interface BoardBrowserResultCheck {
  action_index: number | null;
  kind: string;
  selector_digest: string | null;
  expected_digest: string;
  actual_digest: string | null;
  passed: boolean;
}

export interface BoardBrowserResultPreview {
  schema_version: 1;
  capability_id: "browser.public-task.v1";
  artifact_id: string;
  readback_id: string;
  content_sha256: string;
  file_path: string;
  extracts: BoardBrowserResultExtract[];
  checks: BoardBrowserResultCheck[];
  request_count: number;
}

export type BoardArtifactRecord = ArtifactRecord & {
  partialReceiptBinding?: PartialArtifactInspectionBinding;
  browserResultRequested?: boolean;
  browserResult?: BoardBrowserResultPreview | null;
  calendarResultRequested?: boolean;
  calendarResult?: BoardCalendarResultPreview | null;
};

export function isBoardBoundWorkflowRun(workflow: WorkflowRunRecord): workflow is BoardBoundWorkflowRun {
  return (workflow as Partial<BoardBoundWorkflowRun>)[BOARD_BOUND_WORKFLOW] === true;
}

export function boardBoundRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null;
}

export function boardBoundRecords(value: unknown): Record<string, unknown>[] {
  return Array.isArray(value)
    ? value.flatMap((entry) => {
        const record = boardBoundRecord(entry);
        return record ? [record] : [];
      })
    : [];
}

export function boardSafeReceiptIdentifier(value: unknown, maxLength = 256): string | null {
  if (typeof value !== "string" || value.length === 0 || value.length > maxLength) return null;
  return /^[A-Za-z0-9:_-]+$/.test(value) ? value : null;
}

export function boardSafeReceiptDigest(value: unknown): string | null {
  return typeof value === "string" && /^[a-f0-9]{64}$/i.test(value) ? value.toLowerCase() : null;
}

export function boardSafeReceiptPath(value: unknown): string | null {
  if (
    typeof value !== "string"
    || value.length === 0
    || value.length > 512
    || value.startsWith("/")
    || value.includes("\\")
    || value.includes("\u0000")
  ) return null;
  const segments = value.split("/");
  return segments.some((segment) => segment.length === 0 || segment === "." || segment === "..")
    ? null
    : value;
}

export function boardSafeReceiptText(value: unknown, maxLength: number): string | null {
  if (typeof value !== "string" || value.length > maxLength) return null;
  return /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/.test(value) ? null : value;
}

export function boardUtf8ByteLength(value: string): number {
  if (typeof TextEncoder !== "undefined") return new TextEncoder().encode(value).length;
  return value.length;
}

export function isBrowserResultReference(reference: WorkBoardReceiptReference): boolean {
  if (reference.artifact_type === BROWSER_RESULT_ARTIFACT_TYPE) return true;
  const path = reference.file_path;
  return typeof path === "string"
    && /^artifacts\/work-board\/browser\/result-[a-f0-9]{32}\.json$/i.test(path);
}

export function isCalendarResultReference(reference: WorkBoardReceiptReference): boolean {
  if (reference.artifact_type === CALENDAR_RESULT_ARTIFACT_TYPE) return true;
  const path = reference.file_path;
  return typeof path === "string" && /^artifacts\/work-board\/calendar\/result-[a-f0-9]{32}\.json$/i.test(path);
}

export function normalizeBoardCalendarResult(
  value: unknown,
  reference: WorkBoardReceiptReference,
): BoardCalendarResultPreview | null {
  const parsed = validateCalendarResultPreview(value);
  if (!parsed) return null;
  const path = boardSafeReceiptPath(parsed.file_path);
  const digest = boardSafeReceiptDigest(
    typeof parsed.content_sha256 === "string"
      ? parsed.content_sha256.replace(/^sha256:/i, "")
      : parsed.content_sha256,
  );
  if (!path || !digest || !reference.artifact_id || reference.artifact_id !== parsed.artifact_id
    || !reference.readback_id || reference.readback_id !== parsed.readback_id
    || !reference.file_path || reference.file_path !== path
    || !reference.content_sha256 || reference.content_sha256.replace(/^sha256:/i, "").toLowerCase() !== digest) return null;
  return {
    ...parsed,
    file_path: path,
    content_sha256: digest,
  };
}

export function normalizeBoardBrowserResult(
  value: unknown,
  reference: WorkBoardReceiptReference,
): BoardBrowserResultPreview | null {
  const record = boardBoundRecord(value);
  if (!record || record.schema_version !== 1 || record.capability_id !== "browser.public-task.v1") return null;
  const artifactId = boardSafeReceiptIdentifier(record.artifact_id);
  const readbackId = boardSafeReceiptIdentifier(record.readback_id);
  const contentSha256 = boardSafeReceiptDigest(record.content_sha256);
  const filePath = boardSafeReceiptPath(record.file_path);
  if (!artifactId || !readbackId || !contentSha256 || !filePath) return null;
  if (
    !reference.artifact_id
    || reference.artifact_id !== artifactId
    || !reference.readback_id
    || reference.readback_id !== readbackId
    || !reference.file_path
    || reference.file_path !== filePath
    || !reference.content_sha256
    || reference.content_sha256.toLowerCase() !== contentSha256
  ) return null;

  const rawExtracts = record.extracts;
  const rawChecks = record.checks;
  if (!Array.isArray(rawExtracts) || rawExtracts.length > BROWSER_RESULT_MAX_EXTRACTS) return null;
  if (!Array.isArray(rawChecks) || rawChecks.length > BROWSER_RESULT_MAX_CHECKS) return null;

  const extracts: BoardBrowserResultExtract[] = [];
  for (const value of rawExtracts) {
    const item = boardBoundRecord(value);
    if (!item) return null;
    const actionIndex = item.action_index;
    const attribute = item.attribute === null ? null : boardSafeReceiptText(item.attribute, 128);
    const selectorDigest = boardSafeReceiptDigest(item.selector_digest);
    const extractValue = boardSafeReceiptText(item.value, BROWSER_RESULT_MAX_BYTES);
    if (
      typeof actionIndex !== "number"
      || !Number.isInteger(actionIndex)
      || actionIndex < 0
      || actionIndex > 7
      || item.kind !== "extract"
      || (item.attribute !== null && attribute === null)
      || (attribute !== null && !BROWSER_RESULT_ATTRIBUTES.has(attribute))
      || !selectorDigest
      || extractValue === null
    ) return null;
    extracts.push({
      action_index: actionIndex,
      kind: "extract",
      attribute,
      selector_digest: selectorDigest,
      value: extractValue,
    });
  }

  const checks: BoardBrowserResultCheck[] = [];
  for (const value of rawChecks) {
    const item = boardBoundRecord(value);
    if (!item) return null;
    const actionIndex = item.action_index === null ? null : item.action_index;
    const kind = boardSafeReceiptText(item.kind, 128);
    const selectorDigest = item.selector_digest === null ? null : boardSafeReceiptDigest(item.selector_digest);
    const expectedDigest = boardSafeReceiptDigest(item.expected_digest);
    const actualDigest = item.actual_digest === null ? null : boardSafeReceiptDigest(item.actual_digest);
    if (
      (actionIndex !== null && (
        typeof actionIndex !== "number"
        || !Number.isInteger(actionIndex)
        || actionIndex < -1
        || actionIndex > 7
      ))
      || !kind
      || !BROWSER_RESULT_CHECK_KINDS.has(kind)
      || (item.selector_digest !== null && !selectorDigest)
      || !expectedDigest
      || (item.actual_digest !== null && !actualDigest)
      || typeof item.passed !== "boolean"
    ) return null;
    checks.push({
      action_index: actionIndex,
      kind,
      selector_digest: selectorDigest,
      expected_digest: expectedDigest,
      actual_digest: actualDigest,
      passed: item.passed,
    });
  }

  const requestCount = record.request_count;
  if (
    typeof requestCount !== "number"
    || !Number.isInteger(requestCount)
    || requestCount < 0
    || requestCount > 32
  ) return null;
  const boundedPayload = JSON.stringify({ extracts, checks });
  if (typeof boundedPayload !== "string" || boardUtf8ByteLength(boundedPayload) > BROWSER_RESULT_MAX_BYTES) return null;

  return {
    schema_version: 1,
    capability_id: "browser.public-task.v1",
    artifact_id: artifactId,
    readback_id: readbackId,
    content_sha256: contentSha256,
    file_path: filePath,
    extracts,
    checks,
    request_count: requestCount,
  };
}

export function boardBoundStatus(value: unknown): WorkflowRunRecord["status"] {
  switch (value) {
    case "succeeded":
      return "succeeded";
    case "failed":
      return "failed";
    case "degraded":
      return "degraded";
    case "awaiting_approval":
      return "awaiting_approval";
    case "approved":
      return "approved";
    case "denied":
      return "denied";
    case "blocked":
    case "unknown_external_effect":
    case "cost_liability":
    case "cancelled":
      return "degraded";
    default:
      return "running";
  }
}

export function normalizeBoardBoundWorkflowJob(
  value: Record<string, unknown>,
  ownerSessionId: string,
): BoardBoundWorkflowRun | null {
  const jobId = typeof value.job_id === "string" && value.job_id.trim() ? value.job_id.trim() : null;
  if (!jobId || !ownerSessionId) return null;
  const parentJobId = typeof value.parent_job_id === "string" && value.parent_job_id.trim()
    ? value.parent_job_id.trim()
    : null;
  const jobKind = typeof value.job_kind === "string" && value.job_kind.trim()
    ? value.job_kind.trim()
    : "board durable job";
  const startedAt = typeof value.started_at === "string" ? value.started_at : "";
  const updatedAt = typeof value.updated_at === "string" ? value.updated_at : startedAt;
  const artifactReceipts = boardBoundRecords(value.artifacts).filter(
    (receipt) => typeof receipt.artifact_id === "string" && typeof receipt.file_path === "string",
  );
  const effectReceipts = boardBoundRecords(value.effects).map((receipt) => {
    // Never propagate the opaque raw effect handle into inspector state.
    // The API returns only its stable 16-hex digest prefix.
    const safeReceipt = { ...receipt };
    delete safeReceipt.effect_id;
    delete safeReceipt.effect_id_digest;
    const digest = typeof receipt.effect_id_digest === "string"
      && /^[0-9a-f]{16}$/i.test(receipt.effect_id_digest)
      ? receipt.effect_id_digest.toLowerCase()
      : null;
    return digest ? { ...safeReceipt, effect_id_digest: digest } : safeReceipt;
  });
  const normalized = normalizeWorkflowRun({
    id: jobId,
    run_identity: jobId,
    parent_run_identity: parentJobId,
    tool_name: jobKind,
    workflow_name: jobKind,
    session_id: ownerSessionId,
    status: boardBoundStatus(value.status),
    started_at: startedAt,
    updated_at: updatedAt,
    summary: `Durable board job ${jobId}`,
    artifact_paths: artifactReceipts.flatMap((receipt) => (
      typeof receipt.file_path === "string" ? [receipt.file_path] : []
    )),
    artifact_registry: artifactReceipts.map((receipt) => ({
      ...receipt,
      session_id: ownerSessionId,
      run_id: jobId,
    })),
    effect_receipts: effectReceipts,
  });
  return { ...normalized, [BOARD_BOUND_WORKFLOW]: true };
}

export function boardBoundJobMatchesReference(
  value: Record<string, unknown>,
  reference: WorkBoardReceiptReference,
): boolean {
  const artifactReceipts = boardBoundRecords(value.artifacts);
  const effectReceipts = boardBoundRecords(value.effects);
  const receipts = [...artifactReceipts, ...effectReceipts];
  const directMatch = receipts.some((receipt) => {
    // A board child readback is a parent effect receipt. Its safe projection
    // intentionally omits artifact/readback IDs, so it must pass the bounded
    // effect fence below rather than matching on a path or digest alone.
    if (receipt.effect_type === "board_child_readback") return false;
    if (reference.artifact_id && receipt.artifact_id !== reference.artifact_id) return false;
    if (
      reference.effect_id_digest
      && String(receipt.effect_id_digest ?? "").toLowerCase() !== reference.effect_id_digest.toLowerCase()
    ) return false;
    if (reference.file_path && receipt.file_path !== reference.file_path) return false;
    if (reference.target_path && receipt.target_path !== reference.target_path) return false;
    if (reference.readback_id && receipt.readback_id !== reference.readback_id) return false;
    if (reference.verification_id && receipt.verification_id !== reference.verification_id) return false;
    if (
      reference.content_sha256
      && String(receipt.content_sha256 ?? "").toLowerCase() !== reference.content_sha256.toLowerCase()
    ) return false;
    if (
      reference.target_digest
      && String(receipt.target_digest ?? "").toLowerCase() !== reference.target_digest.toLowerCase()
    ) return false;
    return Boolean(
      reference.artifact_id
      || reference.effect_id_digest
      || reference.file_path
      || reference.target_path
      || reference.readback_id
      || reference.verification_id,
    );
  });
  if (directMatch) return true;

  const referenceEffectDigest = reference.effect_id_digest?.toLowerCase() ?? "";
  if (!/^[0-9a-f]{16}$/.test(referenceEffectDigest)) return false;
  const expectedContentDigests = [reference.content_sha256, reference.target_digest]
    .filter((digest): digest is string => typeof digest === "string" && /^[a-f0-9]{64}$/i.test(digest))
    .map((digest) => digest.toLowerCase());
  if (expectedContentDigests.length === 0) return false;
  return effectReceipts.some((receipt) => {
    if (receipt.effect_type !== "board_child_readback") return false;
    if (receipt.receipt_kind !== "readback" || receipt.status !== "succeeded") return false;
    if (String(receipt.effect_id_digest ?? "").toLowerCase() !== referenceEffectDigest) return false;
    const receiptContentDigests = [receipt.content_sha256, receipt.target_digest, receipt.readback_digest]
      .filter((digest): digest is string => typeof digest === "string" && /^[a-f0-9]{64}$/i.test(digest))
      .map((digest) => digest.toLowerCase());
    if (!expectedContentDigests.every((digest) => receiptContentDigests.includes(digest))) return false;
    const expectedPaths = [reference.file_path, reference.target_path]
      .filter((path): path is string => typeof path === "string" && path.length > 0);
    const receiptPaths = [receipt.file_path, receipt.target_path]
      .filter((path): path is string => typeof path === "string" && path.length > 0);
    return expectedPaths.every((path) => receiptPaths.includes(path));
  });
}
