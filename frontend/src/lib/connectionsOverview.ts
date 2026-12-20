import { API_URL } from "../config/constants";
import type { SettingsTone } from "../components/settings/settingsLayout";
import {
  accountStateSentence,
  desktopAppStatusLine,
  forgejoStatusLine,
  githubStatusLine,
  moltbookStatusLine,
  normalizeTelegramStatus,
  telegramStatusLine,
  type DesktopAppStatusInput,
} from "./accountStatus";
import { apiFetch } from "./api";
import { validateCalendarConnectionsResponse } from "./calendar";
import { cardView } from "./connectorCopy";
import type { ConnectorItem } from "./connectorsApi";
import { validateMailConnectionsResponse } from "./mailApi";
import type { SettingsSectionId } from "./settingsNavigation";

/**
 * The cockpit's "What's connected" list (#1368 slice 7): one row per account
 * or connection that an existing status endpoint reports. Each reader maps one
 * endpoint's payload to rows, with the same words as its Settings → Accounts
 * card (lib/accountStatus.ts). Readers only read; every change happens in
 * Settings, which each row opens at that account's card.
 */

export type ConnectionStatus = "connected" | "needs_attention" | "not_connected" | "unavailable" | "checking";

export interface ConnectionRow {
  /** Stable key, unique across sources. */
  id: string;
  /** The account itself when the payload names one (a label, login or repository), else the service. */
  name: string;
  /** The service, in plain words. */
  kind: string;
  status: ConnectionStatus;
  /** One plain sentence about this connection. */
  line: string;
  /** The row's one action: open this account's card in Settings. */
  section: SettingsSectionId;
}

export interface ConnectionSource {
  id: string;
  kind: string;
  section: SettingsSectionId;
  /** The existing endpoint this source reads. */
  path: string;
  /** Rows from a payload; throws when the payload is not what the endpoint returns. */
  rows(payload: unknown): ConnectionRow[];
}

/** The pill's words; the pill always shows them, so colour is never the only signal. */
export const CONNECTION_STATUS_WORDS: Readonly<Record<ConnectionStatus, string>> = {
  connected: "Connected",
  needs_attention: "Needs attention",
  not_connected: "Not connected",
  unavailable: "Couldn't check",
  checking: "Checking",
};

export const CONNECTION_STATUS_TONE: Readonly<Record<ConnectionStatus, SettingsTone>> = {
  connected: "good",
  needs_attention: "warn",
  not_connected: "off",
  unavailable: "bad",
  checking: "off",
};

/** A card's tone, read as a row status. */
export function statusFromTone(tone: SettingsTone): ConnectionStatus {
  if (tone === "good") return "connected";
  if (tone === "off") return "not_connected";
  return "needs_attention";
}

function invalid(what: string): never {
  throw new Error(`The ${what} status was not in the expected shape.`);
}

function recordOf(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : null;
}

function notConnected(source: Pick<ConnectionSource, "id" | "kind" | "section">, line = "Not connected."): ConnectionRow {
  return { id: source.id, name: source.kind, kind: source.kind, status: "not_connected", line, section: source.section };
}

const telegram: ConnectionSource = {
  id: "telegram",
  kind: "Telegram",
  section: "telegram",
  path: "/api/telegram/status",
  rows(payload) {
    const status = normalizeTelegramStatus(payload) ?? invalid("Telegram");
    const line = telegramStatusLine(status);
    if (line.kind === "not-paired") return [notConnected(this, "Not paired.")];
    // A reported problem on a pairing raises the tone; the line says why, so the pill never sits beside an all-good sentence.
    const words = status.last_error && status.pairing_state === "active" ? `${line.status} Telegram reported a problem.` : line.status;
    return [{ id: this.id, name: this.kind, kind: this.kind, status: statusFromTone(line.tone), line: words, section: this.section }];
  },
};

/** Calendar and Mail list their saved connections; each one still in use is a row. */
function accountListSource(spec: {
  id: string; kind: string; section: SettingsSectionId; path: string; thing: string; connectedLine: string;
  parse: (payload: unknown) => { connection_id: string; label: string; state: string }[];
}): ConnectionSource {
  return {
    id: spec.id,
    kind: spec.kind,
    section: spec.section,
    path: spec.path,
    rows(payload) {
      const live = spec.parse(payload).filter((connection) => connection.state !== "revoked");
      if (live.length === 0) return [notConnected(this)];
      return live.map((connection) => ({
        id: `${spec.id}:${connection.connection_id}`,
        name: connection.label,
        kind: spec.kind,
        status: connection.state === "active" ? "connected" : "needs_attention",
        line: connection.state === "active" ? spec.connectedLine : accountStateSentence(spec.thing, connection.state),
        section: spec.section,
      }));
    },
  };
}

const calendar = accountListSource({
  id: "calendar", kind: "Calendar", section: "calendar", path: "/api/calendar/connections",
  thing: "This calendar", connectedLine: "Connected. Read-only.", parse: validateCalendarConnectionsResponse,
});

const mail = accountListSource({
  id: "mail", kind: "Gmail", section: "mail", path: "/api/capabilities/mail/connections",
  thing: "This Gmail account", connectedLine: "Connected. Read-only.", parse: validateMailConnectionsResponse,
});

const github: ConnectionSource = {
  id: "github",
  kind: "GitHub",
  section: "github",
  path: "/api/capabilities/github/connection",
  rows(payload) {
    const value = recordOf(payload) ?? invalid("GitHub");
    const consent = recordOf(value.consent) ?? invalid("GitHub");
    const repository = typeof value.repository === "string" && value.repository ? value.repository : null;
    if ((value.repository !== null && !repository) || typeof value.credential_configured !== "boolean"
      || typeof consent.state !== "string" || !Array.isArray(consent.actions) || typeof consent.root_bound !== "boolean") invalid("GitHub");
    const actions = consent.actions as unknown[];
    // Nothing chosen and nothing allowed: the card's first step is choosing a repository.
    if (!repository && !value.credential_configured && actions.length === 0) return [notConnected(this, "Not set up.")];
    const line = githubStatusLine({
      repository,
      credential_configured: value.credential_configured as boolean,
      active_job_id: typeof value.active_job_id === "string" ? value.active_job_id : null,
      consent: { state: consent.state as string, actions: actions.map(String), root_bound: consent.root_bound as boolean },
    });
    return [{ id: this.id, name: repository ?? this.kind, kind: this.kind, status: statusFromTone(line.tone), line: line.status, section: this.section }];
  },
};

const forgejo: ConnectionSource = {
  id: "forgejo",
  kind: "Forgejo",
  section: "forgejo",
  path: "/api/capabilities/forgejo/connection",
  rows(payload) {
    const value = recordOf(payload) ?? invalid("Forgejo");
    if (typeof value.configured !== "boolean" || typeof value.state !== "string" || typeof value.provider_login !== "string"
      || typeof value.read_consent_active !== "boolean" || typeof value.available !== "boolean") invalid("Forgejo");
    const connection = {
      configured: value.configured as boolean,
      state: value.state as string,
      provider_login: value.provider_login as string,
      read_consent_active: value.read_consent_active as boolean,
      available: value.available as boolean,
    };
    if (!connection.configured) return [notConnected(this, "Not set up.")];
    const line = forgejoStatusLine(connection);
    // Revoked reads as the card does: disconnected, set it up again.
    if (connection.state === "revoked") return [notConnected(this, line.status)];
    return [{ id: this.id, name: connection.provider_login || this.kind, kind: this.kind, status: statusFromTone(line.tone), line: line.status, section: this.section }];
  },
};

const moltbook: ConnectionSource = {
  id: "moltbook",
  kind: "Moltbook",
  section: "moltbook",
  path: "/api/capabilities/moltbook/connection",
  rows(payload) {
    const value = recordOf(payload) ?? invalid("Moltbook");
    // The same checks as the card's own read.
    if (typeof value.configured !== "boolean" || typeof value.mode !== "string"
      || value.credential_is_consent !== false || value.no_learning !== true) invalid("Moltbook");
    const accountName = typeof value.account_name === "string" && value.account_name ? value.account_name : undefined;
    const line = moltbookStatusLine({ configured: value.configured as boolean, mode: value.mode as string, account_name: accountName });
    if (line.kind === "off") return [notConnected(this, "Not set up.")];
    return [{ id: this.id, name: accountName ?? this.kind, kind: this.kind, status: statusFromTone(line.tone), line: line.status, section: this.section }];
  },
};

function connectorItem(value: unknown): ConnectorItem {
  const item = recordOf(value) ?? invalid("connector");
  if (typeof item.connector_id !== "string" || typeof item.display_name !== "string"
    || typeof item.enabled !== "boolean" || typeof item.available !== "boolean"
    || !Array.isArray(item.capabilities) || !Array.isArray(item.connections)
    || !item.connections.every((connection) => {
      const entry = recordOf(connection);
      return entry && typeof entry.state === "string" && Array.isArray(entry.grants);
    })) invalid("connector");
  return item as unknown as ConnectorItem;
}

/** SDK connectors: one row per connector, as Accounts shows one card each. None listed, no row. */
const connectors: ConnectionSource = {
  id: "connectors",
  kind: "Connectors",
  section: "connectors",
  path: "/api/connectors",
  rows(payload) {
    const list = recordOf(payload)?.connectors;
    if (!Array.isArray(list)) invalid("connector");
    return list.map(connectorItem).map((item) => {
      const view = cardView(item);
      const account = view.connection && view.connection.state !== "revoked" ? view.connection.account_label : "";
      return {
        id: `connector:${item.connector_id}`,
        name: account || item.display_name,
        kind: item.display_name,
        status: statusFromTone(view.tone),
        line: view.status,
        section: this.section,
      };
    });
  },
};

/** Every source, in the order Settings → Accounts lists their cards. */
export const CONNECTION_SOURCES: readonly ConnectionSource[] = [telegram, calendar, mail, github, forgejo, moltbook, connectors];

/** The row a source shows while its read has not answered. */
export function checkingRow(source: ConnectionSource): ConnectionRow {
  return { id: source.id, name: source.kind, kind: source.kind, status: "checking", line: "Checking…", section: source.section };
}

/** The row a source shows when its read failed. */
export function unavailableRow(source: ConnectionSource): ConnectionRow {
  return {
    id: source.id, name: source.kind, kind: source.kind, status: "unavailable",
    line: `Seraph couldn't check ${source.kind}. Try Refresh, or open it in Settings.`, section: source.section,
  };
}

/**
 * Read one source. Throws on a failed or unexpected response. An aborted read
 * leaves the response body unread.
 */
export async function readConnectionSource(source: ConnectionSource, signal: AbortSignal): Promise<ConnectionRow[]> {
  const response = await apiFetch(`${API_URL}${source.path}`, { signal });
  if (signal.aborted) throw new DOMException("The read was stopped.", "AbortError");
  if (!response.ok) throw new Error(`${source.kind} status answered ${response.status}.`);
  const payload: unknown = await response.json();
  if (signal.aborted) throw new DOMException("The read was stopped.", "AbortError");
  return source.rows(payload);
}

/** The Accounts card the desktop row opens; its state comes from continuity, not from a source here. */
export const DESKTOP_SECTION: SettingsSectionId = "native";

/** The desktop app, from the continuity read the cockpit already makes for Connections. */
export interface DesktopConnectionInput {
  /** The daemon block of the last confirmed continuity read, or null when none was confirmed. */
  status: DesktopAppStatusInput | null;
  /** The latest read failed. */
  failed: boolean;
}

export function desktopRow(input: DesktopConnectionInput): ConnectionRow {
  const base: Pick<ConnectionRow, "id" | "name" | "kind" | "section"> = { id: "desktop", name: "Desktop app", kind: "This computer", section: DESKTOP_SECTION };
  if (input.status) {
    const line = desktopAppStatusLine(input.status);
    // A failed refresh never shows the last state as current.
    if (input.failed) {
      return { ...base, status: "unavailable", line: `Seraph can't refresh this right now. Last seen: ${line.status}` };
    }
    return { ...base, status: statusFromTone(line.tone), line: line.status };
  }
  if (input.failed) return { ...base, status: "unavailable", line: "Seraph couldn't check the desktop app. Try Refresh." };
  return { ...base, status: "checking", line: "Checking the desktop app…" };
}

const STATUS_ORDER: Readonly<Record<ConnectionStatus, number>> = {
  needs_attention: 0, unavailable: 1, connected: 2, checking: 3, not_connected: 4,
};

/** What needs you first, then what is connected, then the rest; source order within each. */
export function sortConnectionRows(rows: readonly ConnectionRow[]): ConnectionRow[] {
  return rows.map((row, index) => ({ row, index }))
    .sort((a, b) => STATUS_ORDER[a.row.status] - STATUS_ORDER[b.row.status] || a.index - b.index)
    .map(({ row }) => row);
}

/** The action's accessible name: it keeps the visible words and adds whose card it opens. */
export function connectionActionLabel(row: ConnectionRow): string {
  return row.name === row.kind ? `Open in Settings: ${row.kind}` : `Open in Settings: ${row.kind}, ${row.name}`;
}
