import type { SettingsTone } from "../components/settings/settingsLayout";
import type { MoltbookConnection } from "./moltbook";

/**
 * The plain status of each account, from its own status payload (#1368).
 * Settings → Accounts cards and the cockpit's Connections list both draw
 * from these, so the two never say different things about one account.
 * Loading, failed reads and pending requests stay with each card.
 */

export interface AccountStatusLine {
  status: string;
  tone: SettingsTone;
  detail?: string;
}

function recordOf(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : null;
}

// --- Calendar and Mail -------------------------------------------------------

/** How a saved calendar or mail connection that isn't active is described. */
export const ACCOUNT_STATE_WORDS: Readonly<Record<string, string>> = {
  preparing: "is still being set up",
  expired: "has expired",
  blocked: "is blocked",
  blocked_cleanup: "is blocked until stored results are cleaned up",
};

/** "Work calendar has expired." */
export function accountStateSentence(label: string, state: string): string {
  return `${label} ${ACCOUNT_STATE_WORDS[state] ?? state.replace(/_/g, " ")}.`;
}

// --- Telegram ----------------------------------------------------------------

export interface TelegramConsentState { state: string; expires_at: string | null }
export interface TelegramStatus {
  configured: boolean;
  pairing_state: string;
  operator_id: number | null;
  chat_id: number | null;
  token_fingerprint: string | null;
  transit: TelegramConsentState | null;
  transport_mode: string;
  live_transport: boolean;
  last_error: string | null;
}

export function normalizeTelegramStatus(value: unknown): TelegramStatus | null {
  const record = recordOf(value);
  if (!record || typeof record.pairing_state !== "string") return null;
  const transit = recordOf(recordOf(record.consent)?.telegram_transit);
  return {
    configured: record.configured === true,
    pairing_state: record.pairing_state,
    operator_id: typeof record.operator_id === "number" ? record.operator_id : null,
    chat_id: typeof record.chat_id === "number" ? record.chat_id : null,
    token_fingerprint: typeof record.token_fingerprint === "string" ? record.token_fingerprint : null,
    transit: transit && typeof transit.state === "string"
      ? { state: transit.state, expires_at: typeof transit.expires_at === "string" ? transit.expires_at : null }
      : null,
    transport_mode: typeof record.transport_mode === "string" ? record.transport_mode : "unknown",
    live_transport: record.live_transport === true,
    last_error: typeof record.last_error === "string" && record.last_error.length <= 128 ? record.last_error : null,
  };
}

export type TelegramStatusKind = "not-paired" | "needs-ok" | "no-delivery" | "ready";

export function telegramStatusLine(status: TelegramStatus): AccountStatusLine & { kind: TelegramStatusKind } {
  const paired = status.pairing_state === "active";
  let line: AccountStatusLine & { kind: TelegramStatusKind };
  if (!paired) line = { kind: "not-paired", status: "Not paired.", tone: "off" };
  else if (status.transit?.state !== "active") line = { kind: "needs-ok", status: "Paired. Notices need your OK.", tone: "warn" };
  else if (!status.live_transport) line = { kind: "no-delivery", status: "Paired and allowed, but Telegram delivery isn't available yet.", tone: "warn" };
  else line = { kind: "ready", status: "Paired. Seraph may send you notices.", tone: "good" };
  // last_error also holds poll and control problems, and outlives an unpairing.
  if (status.last_error && paired) return { ...line, tone: "warn", detail: "Telegram reported a problem. See Details." };
  return line;
}

// --- GitHub ------------------------------------------------------------------

export interface GitHubConnectionStatusInput {
  repository: string | null;
  credential_configured: boolean;
  active_job_id: string | null;
  consent: { state: string; actions: readonly string[]; root_bound: boolean };
}

export type GitHubStatusKind = "no-repository" | "no-credential" | "needs-ok" | "allowed";

export function githubStatusLine(connection: GitHubConnectionStatusInput): AccountStatusLine & { kind: GitHubStatusKind } {
  const busy = connection.active_job_id ? "A publication is using this connection right now." : undefined;
  if (!connection.repository) return { kind: "no-repository", status: "Needs your OK. No repository chosen.", tone: "warn", detail: busy };
  if (!connection.credential_configured) return { kind: "no-credential", status: `Needs a credential for ${connection.repository}.`, tone: "warn", detail: busy };
  if (connection.consent.state === "active" && connection.consent.root_bound) {
    return { kind: "allowed", status: `Allowed for ${connection.repository}.`, tone: "good", detail: busy ?? "Each change still asks for your approval." };
  }
  const relogin = connection.consent.actions.length > 0 && !connection.consent.root_bound;
  return {
    kind: "needs-ok",
    status: relogin ? `Needs your OK again for ${connection.repository}. You signed in again.` : `Needs your OK for ${connection.repository}.`,
    tone: "warn",
    detail: busy,
  };
}

// --- Forgejo -----------------------------------------------------------------

export interface ForgejoConnectionStatusInput {
  configured: boolean;
  state: string;
  provider_login: string;
  read_consent_active: boolean;
  available: boolean;
}

export interface ForgejoStatusLine extends AccountStatusLine {
  /** The card's button words, and the Details field it brings into view. */
  action?: string;
  reveal?: string;
}

export function forgejoStatusLine(connection: ForgejoConnectionStatusInput): ForgejoStatusLine {
  if (!connection.configured) return { status: "Off (optional).", tone: "off", action: "Set up", reveal: "forgejo-vault-key" };
  // A revoked connection keeps its login, but a new OK would be refused: it needs setting up again.
  if (connection.state === "revoked") return { status: "Forgejo was disconnected. Set it up again to use it.", tone: "off", action: "Set up", reveal: "forgejo-vault-key" };
  // The login appears once the backend session job has run; with reading already allowed, that job is the next step.
  // Verifying runs a backend session job, which needs Forgejo available.
  if (!connection.provider_login && !connection.available) return { status: "Set up, but Forgejo isn't available to verify the account.", tone: "warn", detail: "Open Details for the reason.", action: "Review", reveal: "forgejo-read-state" };
  // With reading already allowed, the session job is next, and it needs a Goal first.
  if (!connection.provider_login) return { status: "Set up, account not verified.", tone: "warn", action: "Verify account", reveal: connection.read_consent_active ? "forgejo-goal" : "forgejo-read-ack" };
  if (!connection.read_consent_active) return { status: `Signed in as ${connection.provider_login}. Reading needs your OK.`, tone: "warn", action: "Give your OK", reveal: "forgejo-read-ack" };
  if (!connection.available || connection.state !== "active") return { status: `Signed in as ${connection.provider_login}, but Forgejo isn't available right now.`, tone: "warn", detail: "Open Details for the reason.", action: "Review", reveal: "forgejo-read-state" };
  return { status: `Connected as ${connection.provider_login}.`, tone: "good", detail: "Each title change still asks for your approval." };
}

// --- Moltbook ----------------------------------------------------------------

export type MoltbookStatusKind = "off" | "set-up";

export function moltbookStatusLine(connection: Pick<MoltbookConnection, "configured" | "mode" | "account_name">): AccountStatusLine & { kind: MoltbookStatusKind; action?: string } {
  if (!connection.configured) return { kind: "off", status: "Off (optional).", tone: "off", action: "Set up" };
  // The backend keeps the account name after a disable, so mode decides.
  if (connection.mode === "disabled") return { kind: "off", status: "Off.", tone: "off", detail: "Moltbook was turned off. Set it up again to use it.", action: "Set up" };
  // Every import starts as pending_claim with no account name; only a check reads the real claim.
  if (connection.mode === "pending_claim" && connection.account_name) return { kind: "set-up", status: `Set up as ${connection.account_name}, but the account isn't claimed yet.`, tone: "warn", detail: "Posting waits until the account is claimed on Moltbook." };
  return {
    kind: "set-up",
    status: connection.account_name ? `Set up as ${connection.account_name}.` : "Set up. Account not checked yet.",
    tone: connection.account_name ? "good" : "warn",
    detail: "Each read and post asks for your OK.",
  };
}

// --- Desktop app -------------------------------------------------------------

export interface DesktopAppStatusInput {
  connected: boolean;
  daemon_alive?: boolean;
  daemon_state?: string | null;
  last_error_kind?: string | null;
}

export type DesktopStatusKind = "linked" | "off" | "permission" | "waiting" | "not-running";

export function desktopAppStatusLine(status: DesktopAppStatusInput): AccountStatusLine & { kind: DesktopStatusKind } {
  if (status.connected) return { kind: "linked", status: "Desktop link is live.", tone: "good" };
  if (status.last_error_kind === "configured_off" || status.daemon_state === "disabled") return { kind: "off", status: "The desktop app is turned off.", tone: "off" };
  if (status.last_error_kind === "automation_permission_denied") return { kind: "permission", status: "The desktop app needs a permission.", tone: "warn" };
  if (status.daemon_alive) return { kind: "waiting", status: "The desktop app is running and waiting for a window.", tone: "warn" };
  return { kind: "not-running", status: "The desktop app isn't running.", tone: "off" };
}
