import { API_URL } from "../config/constants";
import { apiFetch } from "./api";
import {
  OWN_SERVER_TEST_MAX_SECONDS, normalizeModelFabricSettings, normalizeOwnServerCheck, normalizeOwnServerTest,
} from "./modelFabric";
import type {
  ModelFabricSettingsStatus, OwnServerCheckResult, OwnServerSlotName, OwnServerTestCapability, OwnServerTestResult,
} from "./modelFabric";

/**
 * ADR-040 settings actions for the operator's own server: "Check server"
 * (reads the model list; no inference, no operator content) and "Test" (one
 * real request with fixed content), and the own-server memory re-index. All run
 * only on the operator's click.
 */

/** The page stopped waiting for a reply; the request may still be running. */
export const CLIENT_STOPPED_WAITING = "client_stopped_waiting";

/** A refused or failed request. `status` is null when no answer came back. */
export class OwnServerRequestError extends Error {
  readonly status: number | null;
  readonly code: string | null;
  /** The backend's plain message, when it sent one. */
  readonly serverMessage: string | null;
  constructor(code: string | null, serverMessage: string | null, status: number | null) {
    super(code ?? serverMessage ?? (status === null ? "no answer" : String(status)));
    this.name = "OwnServerRequestError";
    this.status = status;
    this.code = code;
    this.serverMessage = serverMessage;
  }
}

async function refusal(response: Response): Promise<OwnServerRequestError> {
  let detail: unknown = null;
  try { detail = (await response.json())?.detail; } catch { /* not JSON */ }
  if (typeof detail === "string") {
    // A code is snake_case; a plain sentence is the backend's own message.
    return /^[a-z0-9_]+$/.test(detail) ? new OwnServerRequestError(detail, null, response.status)
      : new OwnServerRequestError(null, detail.slice(0, 512), response.status);
  }
  const record = detail && typeof detail === "object" ? detail as Record<string, unknown> : null;
  return new OwnServerRequestError(typeof record?.code === "string" ? record.code : null,
    typeof record?.message === "string" ? record.message : null, response.status);
}

async function post(path: string, body: unknown, timeoutSeconds: number): Promise<Response> {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutSeconds * 1000);
  try {
    return await apiFetch(API_URL + path, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), signal: controller.signal,
    });
  } catch {
    // Seraph stopped waiting (its own bound) or never got an answer.
    throw new OwnServerRequestError(controller.signal.aborted ? CLIENT_STOPPED_WAITING : null, null, null);
  } finally {
    window.clearTimeout(timer);
  }
}

/** The backend's own check bound is 30 s; the page waits a little longer for its reply. */
const CHECK_WAIT_SECONDS = 45;

export interface OwnServerCheckReply { settings: ModelFabricSettingsStatus | null; check: OwnServerCheckResult }

/**
 * "Check server". `baseUrl` omitted checks the saved address. A typed `apiKey`
 * travels with this check only; the stored key goes only to the saved address.
 */
export async function postOwnServerCheck(revision: number, baseUrl?: string, apiKey?: string): Promise<OwnServerCheckReply> {
  const response = await post("/api/settings/model-fabric/own-server/check", {
    expected_policy_revision: revision,
    ...(baseUrl !== undefined ? { base_url: baseUrl } : {}),
    ...(apiKey?.trim() ? { api_key: apiKey } : {}),
  }, CHECK_WAIT_SECONDS);
  if (!response.ok) throw await refusal(response);
  const body = await response.json();
  const check = normalizeOwnServerCheck(body?.own_server_check);
  if (!check) throw new OwnServerRequestError("own_server_check_unreadable", null, response.status);
  return { settings: normalizeModelFabricSettings(body), check };
}

/** The Test each slot runs by default. */
const DEFAULT_CAPABILITY: Record<OwnServerSlotName, OwnServerTestCapability> = { text: "text", vision: "vision", embedding: "embedding" };

/**
 * "Test": one real request with fixed content (no operator data) to a slot's
 * model: fixed text (text), a tiny fixed image or a fixed JSON-schema request
 * (vision), or one fixed sentence whose vector size is reported (embedding).
 */
export async function postOwnServerTest(
  slotTimeoutSeconds: number, slot: OwnServerSlotName = "text", capability: OwnServerTestCapability = DEFAULT_CAPABILITY[slot],
): Promise<OwnServerTestResult> {
  const timeout = Math.max(1, Math.min(Math.ceil(slotTimeoutSeconds), OWN_SERVER_TEST_MAX_SECONDS));
  const response = await post("/api/settings/model-fabric/canary", {
    profile_id: `own_server.${slot}`, capability, timeout_seconds: timeout,
  }, timeout + 30);
  if (!response.ok) throw await refusal(response);
  const result = normalizeOwnServerTest(await response.json());
  if (!result) throw new OwnServerRequestError("own_server_response_invalid", null, response.status);
  return result;
}

/** Starting or cancelling a re-index answers quickly; the run itself is a background job. */
const REINDEX_WAIT_SECONDS = 30;
const REINDEX_PATH = "/api/settings/model-fabric/near-tee/embedding-reindex";

/** An idempotency key for one start click. */
export function requestUuid(): string {
  if (typeof globalThis.crypto?.randomUUID === "function") return globalThis.crypto.randomUUID();
  // A canonical RFC 4122 version 4 UUID from the platform's secure random source.
  const bytes = new Uint8Array(16);
  globalThis.crypto.getRandomValues(bytes);
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

export interface OwnServerReindexStart {
  revision: number;
  maxItems: number;
  /** `destination.id` from the status the operator looked at; the backend refuses any other. */
  destinationId: string;
}

/**
 * Start (or resume) the memory re-index on the embedding slot's provider. Only
 * from the operator's click with their tick naming the destination; it never
 * starts by itself.
 */
export async function postOwnServerReindexStart({ revision, maxItems, destinationId }: OwnServerReindexStart): Promise<void> {
  const response = await post(REINDEX_PATH, {
    expected_policy_revision: revision, max_items: maxItems, memory_egress_acknowledged: true,
    request_uuid: requestUuid(), memory_egress_destination: destinationId,
  }, REINDEX_WAIT_SECONDS);
  if (!response.ok) throw await refusal(response);
}

/** Cancel a running re-index; starting again later resumes from its checkpoint. */
export async function postOwnServerReindexCancel(jobId: string): Promise<void> {
  const response = await post(`${REINDEX_PATH}/cancel`, { job_id: jobId }, REINDEX_WAIT_SECONDS);
  if (!response.ok) throw await refusal(response);
}
