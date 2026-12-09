import { API_URL } from "../config/constants";
import { apiFetch } from "./api";
import {
  OWN_SERVER_TEST_MAX_SECONDS, normalizeModelFabricSettings, normalizeOwnServerCheck, normalizeOwnServerTest,
} from "./modelFabric";
import type { ModelFabricSettingsStatus, OwnServerCheckResult, OwnServerTestResult } from "./modelFabric";

/**
 * ADR-040 settings actions for the operator's own server: "Check server"
 * (reads the model list; no inference, no operator content) and "Test" (one
 * real request with fixed text). Both run only on the operator's click.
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

/** "Test": one real request with fixed text to the text slot's model. */
export async function postOwnServerTest(slotTimeoutSeconds: number): Promise<OwnServerTestResult> {
  const timeout = Math.max(1, Math.min(Math.ceil(slotTimeoutSeconds), OWN_SERVER_TEST_MAX_SECONDS));
  const response = await post("/api/settings/model-fabric/canary", {
    profile_id: "own_server.text", capability: "text", timeout_seconds: timeout,
  }, timeout + 30);
  if (!response.ok) throw await refusal(response);
  const result = normalizeOwnServerTest(await response.json());
  if (!result) throw new OwnServerRequestError("own_server_response_invalid", null, response.status);
  return result;
}
