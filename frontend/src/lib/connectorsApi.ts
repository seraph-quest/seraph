import { API_URL } from "../config/constants";
import { apiFetch } from "./api";

/**
 * The connector SDK routes (#1309 slice 5): `/api/connectors/*`. The backend
 * owns every check; this module only carries requests and typed refusals.
 * Approving a send uses the existing approval route with the digest of the
 * exact payload the review showed.
 */

export interface ConnectorScope { scope: string; why: string }
export interface ConnectorCapability {
  id: string;
  kind: "read" | "draft" | "send" | "write";
  grant_selectors: string[];
  evidence: boolean;
  effect_readback: boolean;
  data_classes: string[];
  drafts_for: string | null;
  readback: string | null;
  payload_fields: string[];
  target_fields: string[];
}
export interface ConnectorGrant {
  grant_id: string;
  capability_id: string;
  selectors: Record<string, string[] | number>;
  model_egress_allowed: boolean;
  state: "active" | "revoked";
  revision: number;
}
export interface ConnectorRead { job_id: string; capability_id: string | null; status: string; revision: number; reason: string | null }
export interface ConnectorSend {
  job_id: string;
  connector_id: string;
  connection_id: string;
  capability_id: string;
  approval_id: string;
  approval_status: string | null;
  payload_digest: string;
  status: string;
  revision: number;
  effect: string | null;
  resolved_by: string | null;
  reason: string | null;
  /** A check that finished after the operator settled the send: kept and shown, it changes nothing. */
  late_readback: "observed" | "not_observed" | null;
  /** Reading the message to approve it, approving and sending work only in the session that drafted it. */
  drafted_here: boolean;
}
export interface ConnectorConnection {
  connection_id: string;
  connector_id: string;
  auth_method: string;
  account_label: string;
  granted_scopes: string[];
  state: "preparing" | "ready" | "revoking" | "revoked" | "needs_reconnect";
  revision: number;
  login_pending: boolean;
  provider_revoke: string | null;
  grants: ConnectorGrant[];
  reads: ConnectorRead[];
  sends: ConnectorSend[];
}
export interface ConnectorItem {
  connector_id: string;
  display_name: string;
  enabled: boolean;
  /** Null when the connector is no longer reviewed (its connections still show, to disconnect). */
  profile_row: string | null;
  runtime: boolean;
  available: boolean;
  unavailable_reason: string | null;
  auth_methods: { id: string; kind: string; revoke_supported: boolean }[];
  scopes: ConnectorScope[];
  data_classes: string[];
  capabilities: ConnectorCapability[];
  connections: ConnectorConnection[];
}
/** Typed schema/description drift record for one allowed MCP tool (#1553). */
export interface McpToolSchemaDrift {
  server_name: string;
  tool_name: string;
  pinned_digest: string | null;
  current_digest: string;
  description_changed: boolean;
  input_schema_changed: boolean;
  reason: string;
}
/** One tool an installed MCP server listed, as its card shows it (#1309 slice 6, #1553 drift pins). */
export interface McpCardTool {
  name: string;
  kind: "read" | "send";
  allowed: boolean;
  schema_drifted?: boolean;
  pinned_digest?: string | null;
  current_digest?: string | null;
  requires_reallow?: boolean;
}
/** An installed MCP server as an Accounts card: a view of it, never a new path (#1309 slice 6, design §5). */
export interface McpCard {
  /** The server's config key, used only in request paths; never shown. */
  server: string;
  connector_id: string;
  display_name: string;
  /** `off_in_setup`: turned on, but MCP is off in this setup (the external-adapters seam holds it back). */
  state: "installed_off" | "on_no_tools" | "on" | "server_down" | "off_in_setup";
  enabled: boolean;
  connected: boolean;
  /** The card manages the allow list; a server without one keeps every tool, as before. */
  card_managed: boolean;
  sends_always_ask: boolean;
  /** Managed by an installed package: changed through the package, not here. */
  packaged: boolean;
  package: string | null;
  /** Tools the agent can use: on a server the card does not manage, every tool it listed. */
  allowed_count: number;
  /** Allowed tools blocked because their description or input schema drifted since pinning (#1553). */
  drifted_tools?: McpToolSchemaDrift[];
  /** Tools left off the card: names listed more than once, names it can't show plainly, and names that can
   * pass for letters of another script (#1553 carry-over, confusable names). */
  left_off: { name_collisions: number; unshowable: number; look_alike: number };
  tools: McpCardTool[];
  manifest: { provider_kind: "mcp"; data_classes: string[]; scopes: string[]; egress: string[] };
}
export interface SendReview { send: ConnectorSend; review: { payload: Record<string, unknown>; payload_digest: string } | null }

export class ConnectorRequestError extends Error {
  constructor(readonly status: number, readonly code: string | null) {
    super(code ?? `Request failed (${status}).`);
  }
}

async function call<T>(path: string, init?: { method?: string; body?: unknown; signal?: AbortSignal }): Promise<T> {
  const response = await apiFetch(API_URL + path, {
    method: init?.method ?? "GET",
    headers: init?.body === undefined ? undefined : { "Content-Type": "application/json" },
    body: init?.body === undefined ? undefined : JSON.stringify(init.body),
    signal: init?.signal,
  });
  const payload = await response.json().catch(() => null) as { detail?: { code?: unknown } } | null;
  if (!response.ok) {
    const code = payload?.detail && typeof payload.detail.code === "string" ? payload.detail.code : null;
    throw new ConnectorRequestError(response.status, code);
  }
  return payload as T;
}

const enc = encodeURIComponent;
const post = <T>(path: string, body: unknown = {}) => call<T>(path, { method: "POST", body });

export const connectorsApi = {
  list: (signal?: AbortSignal) => call<{ connectors: ConnectorItem[] }>("/api/connectors", { signal }),
  /** `replacesConnectionId` (Reconnect only) names the one connection the finished sign-in replaces. */
  connect: (connectorId: string, authMethod: string, replacesConnectionId?: string) =>
    post<{ connection_id: string; revision: number; authorize_url: string }>(`/api/connectors/${enc(connectorId)}/connect`,
      replacesConnectionId ? { auth_method: authMethod, replaces_connection_id: replacesConnectionId } : { auth_method: authMethod }),
  callback: (body: { state: string; code?: string; error?: string }) =>
    post<{ connection: ConnectorConnection; finished: boolean }>("/api/connectors/callback", body),
  cancelConnect: (connectionId: string) => post(`/api/connectors/connections/${enc(connectionId)}/cancel-connect`),
  disconnect: (connectionId: string, expectedRevision: number) =>
    post<{ message: string; provider_revoke: string }>(`/api/connectors/connections/${enc(connectionId)}/disconnect`, { expected_revision: expectedRevision }),
  createGrant: (connectionId: string, body: { capability_id: string; expected_connection_revision: number; selectors: Record<string, unknown>; model_egress_allowed: boolean }) =>
    post<{ grant: ConnectorGrant }>(`/api/connectors/connections/${enc(connectionId)}/grants`, body),
  /** All or nothing: the listed grants end and the new ones start in one transaction. */
  replaceGrants: (connectionId: string, body: { expected_connection_revision: number; grants: { capability_id: string; selectors: Record<string, unknown> }[]; replace: { grant_id: string; expected_revision: number }[]; model_egress_allowed: boolean }) =>
    post<{ grants: ConnectorGrant[] }>(`/api/connectors/connections/${enc(connectionId)}/grants/replace`, body),
  revokeGrant: (grantId: string, expectedRevision: number) =>
    post<{ grant: ConnectorGrant }>(`/api/connectors/grants/${enc(grantId)}/revoke`, { expected_revision: expectedRevision }),
  cancelRead: (jobId: string) => post<{ read: ConnectorRead }>(`/api/connectors/reads/${enc(jobId)}/cancel`),
  getSend: (jobId: string) => call<SendReview>(`/api/connectors/sends/${enc(jobId)}`),
  /** The existing approval path; the digest is the one the review showed, so the approval binds to it. */
  approveShown: (approvalId: string, payloadDigest: string) =>
    post(`/api/approvals/${enc(approvalId)}/approve`, { payload_digest: payloadDigest }),
  send: (jobId: string) => post<{ send: ConnectorSend }>(`/api/connectors/sends/${enc(jobId)}/send`),
  discard: (jobId: string) => post<{ send: ConnectorSend }>(`/api/connectors/sends/${enc(jobId)}/discard`),
  checkAgain: (jobId: string, requestKey: string) =>
    post<{ send: ConnectorSend }>(`/api/connectors/sends/${enc(jobId)}/check-again`, { request_key: requestKey }),
  verdict: (jobId: string, verdict: "sent" | "not_sent", expectedRevision: number) =>
    post<{ send: ConnectorSend }>(`/api/connectors/sends/${enc(jobId)}/verdict`, { verdict, expected_revision: expectedRevision }),
  mcpCards: (signal?: AbortSignal) => call<{ cards: McpCard[] }>("/api/connectors/mcp", { signal }),
  /** Installs the server off, with no tool allowed and no credential: installing grants nothing. */
  installMcp: (name: string, url: string, description = "") =>
    post<{ card: McpCard }>("/api/connectors/mcp", { name, url, description }),
  /** The existing token route: the token goes to the vault; an installed (off) server is not contacted. */
  setMcpToken: (server: string, token: string) =>
    call<unknown>(`/api/mcp/servers/${enc(server)}/token`, { method: "POST", body: { token } }),
  turnOnMcp: (server: string) => post<{ card: McpCard }>(`/api/connectors/mcp/${enc(server)}/turn-on`),
  chooseMcpTools: (server: string, allowed: string[]) =>
    post<{ card: McpCard }>(`/api/connectors/mcp/${enc(server)}/tools`, { allowed }),
  /** Explicitly re-pin a drifted allowed MCP tool using its reviewed current SHA-256 digest (#1553). */
  reallowMcpTool: (server: string, toolName: string, expectedCurrentDigest: string) =>
    post<{
      status: string;
      server: string;
      tool_name: string;
      previous_digest: string | null;
      pinned_digest: string;
      allowed_tools_revision: number;
      card: McpCard;
    }>(`/api/mcp/servers/${enc(server)}/tools/${enc(toolName)}/reallow`, {
      expected_current_digest: expectedCurrentDigest,
    }),
  checkMcpAgain: (server: string) => post<{ card: McpCard }>(`/api/connectors/mcp/${enc(server)}/check-again`),
};

export const CONNECTOR_CALLBACK_PATH = "/connectors/callback";
