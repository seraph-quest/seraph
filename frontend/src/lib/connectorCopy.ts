import type { ConnectorCapability, ConnectorConnection, ConnectorItem, ConnectorSend, McpCard } from "./connectorsApi";
import type { SettingsTone } from "../components/settings/settingsLayout";

/**
 * Plain words for the generic Accounts connector card (#1309 slice 5, design §6).
 * Status line and one button above the fold; ids, scopes and codes never appear here.
 */

export type CardState =
  | "not_connected" | "signing_in" | "connecting" | "connected_nothing_shared" | "reading"
  | "needs_reconnect" | "disconnecting" | "disconnected" | "off";
export type CardAction = "connect" | "cancel_sign_in" | "choose" | "change" | "reconnect" | "connect_again";

export interface CardView {
  state: CardState;
  status: string;
  tone: SettingsTone;
  action: { kind: CardAction; label: string } | null;
  connection: ConnectorConnection | null;
}

const SELECTOR_NOUNS: Record<string, [string, string]> = {
  channel: ["channel", "channels"],
  label: ["label", "labels"],
  conversation: ["conversation", "conversations"],
  calendar: ["calendar", "calendars"],
  repository: ["repository", "repositories"],
};

const DATA_CLASS_WORDS: Record<string, string> = {
  message_metadata: "who sent messages and when",
  message_body: "message text",
  attachment: "attachments",
  calendar_event: "calendar events",
  contact_identity: "names and addresses of people",
  channel_list: "the list of channels",
  channel_message: "messages in channels you picked",
  direct_message: "direct messages you picked",
  repository_activity: "activity in repositories you picked",
  issue_text: "issue text",
  file_content: "file contents",
  account_identity: "your account name",
  external_tool_data: "whatever this server's tools read and send",
};

const READ_WORDS: Record<string, string> = {
  message_body: "messages", channel_message: "messages", direct_message: "messages", message_metadata: "messages",
  calendar_event: "events", issue_text: "issues", file_content: "files", repository_activity: "activity",
  attachment: "attachments",
};

export const MODEL_CONSENT = "Seraph may send this text to the NEAR model, which sees it as plain text.";

export function dataClassWords(dataClass: string): string {
  return DATA_CLASS_WORDS[dataClass] ?? dataClass.replace(/_/g, " ");
}

/** The read capabilities a "Choose" grants: every read that picks items. */
export function choosableReads(item: ConnectorItem): ConnectorCapability[] {
  return item.capabilities.filter((cap) => cap.kind === "read" && cap.grant_selectors.some((name) => name in SELECTOR_NOUNS));
}

/** The item selector the card talks about ("channel"), from the first read that keeps evidence. */
export function primarySelector(item: ConnectorItem): string | null {
  const reads = choosableReads(item);
  const primary = reads.find((cap) => cap.evidence) ?? reads[0];
  return primary?.grant_selectors.find((name) => name in SELECTOR_NOUNS) ?? null;
}

export function selectorNoun(selector: string | null, count = 2): string {
  if (!selector) return count === 1 ? "item" : "items";
  const [one, many] = SELECTOR_NOUNS[selector] ?? [selector, selector + "s"];
  return count === 1 ? one : many;
}

export function readConsent(item: ConnectorItem): string {
  const reads = choosableReads(item);
  const classes = reads.flatMap((cap) => cap.data_classes);
  const what = classes.map((name) => READ_WORDS[name]).find(Boolean) ?? "what is";
  return `Seraph may read ${what} in these ${selectorNoun(primarySelector(item))}. It sends nothing.`;
}

export function sendConsent(item: ConnectorItem, send: ConnectorSend, payload: Record<string, unknown>): string {
  const capability = item.capabilities.find((cap) => cap.id === send.capability_id);
  const field = capability?.target_fields[0];
  const value = field ? payload[field] : undefined;
  const target = typeof value === "string" ? (field === "channel" ? "#" + value.replace(/^#/, "") : value) : null;
  return target ? `Send this exact message to ${target}? It goes once.` : "Send this exact message? It goes once.";
}

/** Every connection still holding something (a key, grants, drafts): each keeps its own Disconnect. */
export function liveConnections(item: ConnectorItem): ConnectorConnection[] {
  return item.connections.filter((value) => value.state !== "revoked");
}

/** The connection the card describes: the newest one still in use, else the newest ended one. */
export function currentConnection(item: ConnectorItem): ConnectorConnection | null {
  const newest = [...item.connections].reverse();
  return newest.find((value) => value.state !== "revoked") ?? newest[0] ?? null;
}

function revokeSupported(item: ConnectorItem, connection: ConnectorConnection): boolean {
  return item.auth_methods.some((method) => method.id === connection.auth_method && method.revoke_supported);
}

export function disconnectedStatus(item: ConnectorItem, connection: ConnectorConnection): string {
  const name = item.display_name;
  const unsure = connection.provider_revoke === "failed"
    || ((connection.provider_revoke ?? "not_attempted") === "not_attempted" && revokeSupported(item, connection));
  return unsure
    ? `Seraph deleted its key. ${name} may still list the app. Remove it in ${name}.`
    : "Disconnected. Seraph deleted its key.";
}

export function sharedCount(item: ConnectorItem, connection: ConnectorConnection): number {
  const selector = primarySelector(item);
  const values = new Set<string>();
  for (const grant of connection.grants) {
    if (grant.state !== "active") continue;
    const picked = selector ? grant.selectors[selector] : undefined;
    if (Array.isArray(picked)) picked.forEach((value) => values.add(value));
  }
  return values.size;
}

export function cardView(item: ConnectorItem): CardView {
  const name = item.display_name;
  const connection = currentConnection(item);
  if (!item.enabled || !item.available) {
    return { state: "off", status: "Off in this setup.", tone: "off", action: null, connection };
  }
  if (!connection) {
    return { state: "not_connected", status: "Not connected.", tone: "off", action: { kind: "connect", label: `Connect ${name}` }, connection };
  }
  switch (connection.state) {
    case "preparing":
      return connection.login_pending
        ? { state: "signing_in", status: "Sign-in not finished.", tone: "warn", action: { kind: "cancel_sign_in", label: "Cancel sign-in" }, connection }
        : { state: "connecting", status: "Connecting…", tone: "warn", action: null, connection };
    case "needs_reconnect":
      return { state: "needs_reconnect", status: `${name} stopped accepting Seraph's key.`, tone: "bad", action: { kind: "reconnect", label: "Reconnect" }, connection };
    case "revoking":
      return { state: "disconnecting", status: "Disconnecting…", tone: "warn", action: null, connection };
    case "revoked":
      return { state: "disconnected", status: disconnectedStatus(item, connection), tone: "off", action: { kind: "connect_again", label: "Connect again" }, connection };
    case "ready":
    default: {
      const count = sharedCount(item, connection);
      if (count === 0) {
        const account = connection.account_label ? `Connected as ${connection.account_label}.` : "Connected.";
        return { state: "connected_nothing_shared", status: `${account} Seraph can't read anything yet.`, tone: "good",
          action: { kind: "choose", label: `Choose ${selectorNoun(primarySelector(item))}` }, connection };
      }
      return { state: "reading", status: `Reading ${count} ${selectorNoun(primarySelector(item), count)}.`, tone: "good",
        action: { kind: "change", label: "Change" }, connection };
    }
  }
}

/** The provider stopped accepting Seraph's key: a new draft is needed after reconnecting. */
const KEY_REASONS = new Set(["connector_needs_reconnect", "connector_token_response_invalid"]);

/** A check that finished after the operator's answer: shown as it is, it changes nothing. */
function lateCheck(send: ConnectorSend): string {
  if (send.late_readback === "observed") return " A later check found the message.";
  if (send.late_readback === "not_observed") return " A later check didn't find the message.";
  return "";
}

/** One plain line for a send; `needs` says which controls it offers. */
export function sendLine(item: ConnectorItem, send: ConnectorSend): { text: string; needs: "review" | "send" | "unknown" | null } {
  const name = item.display_name;
  const elsewhere = " Open Seraph where you drafted it to approve or send it.";
  if (send.status === "accepted" && send.approval_status === "pending") {
    return send.drafted_here === false ? { text: "Waiting for your OK." + elsewhere, needs: null } : { text: "Waiting for your OK.", needs: "review" };
  }
  if (send.status === "accepted" && send.approval_status === "approved") {
    return send.drafted_here === false ? { text: "Approved. Not sent yet." + elsewhere, needs: null } : { text: "Approved. Not sent yet.", needs: "send" };
  }
  if (send.status === "queued" || send.status === "running") return { text: "Sending…", needs: null };
  if (send.status === "succeeded") {
    return { text: send.resolved_by === "operator_verdict" ? "Sent. You confirmed it." + lateCheck(send) : "Sent.", needs: null };
  }
  if (send.status === "unknown_external_effect") {
    return { text: "Seraph can't tell if this was sent. It won't try again on its own.", needs: "unknown" };
  }
  // Ended without sending: say so plainly, and why when it helps.
  if (send.effect === "rejected" || send.reason === "connector_send_rejected") return { text: `Not sent. ${name} refused it.`, needs: null };
  if (send.reason === "connector_draft_discarded") return { text: "Not sent. You dropped this draft.", needs: null };
  if (send.reason === "connector_connection_revoked") return { text: "Not sent. Disconnecting cancelled it.", needs: null };
  if (send.reason === "connector_send_operator_not_sent") return { text: "Not sent. You checked." + lateCheck(send), needs: null };
  if (send.reason && KEY_REASONS.has(send.reason)) {
    return { text: `Not sent. ${name} stopped accepting Seraph's key, so nothing went out. Write the message again.`, needs: null };
  }
  if (send.reason === "connector_refresh_failed") {
    return { text: `Not sent. Seraph couldn't renew its access to ${name}, so nothing went out.`, needs: null };
  }
  if (send.reason === "connector_connection_changed") {
    return { text: "Not sent. The connection changed before it went out, so nothing went out.", needs: null };
  }
  if (send.reason === "connector_credential_revoked") {
    return { text: "Not sent. The connection was disconnected before it went out.", needs: null };
  }
  return { text: "Not sent. Nothing left Seraph.", needs: null };
}


// ------------------------------------------------------------------ MCP-backed cards (#1309 slice 6, design §5)

export type McpCardAction = "turn_on" | "choose_tools" | "change" | "check_again";

export interface McpCardView {
  status: string;
  tone: SettingsTone;
  action: { kind: McpCardAction; label: string } | null;
}

/** Status line and the one button for an installed MCP server, in the design §5 words. */
export function mcpCardView(card: McpCard): McpCardView {
  const view = ((): McpCardView => {
    switch (card.state) {
      case "installed_off":
        return { status: "Installed. It can't do anything until you allow it.", tone: "off", action: { kind: "turn_on", label: "Turn on" } };
      case "on_no_tools":
        return { status: "Connected. No tools allowed yet.", tone: "warn", action: { kind: "choose_tools", label: "Choose tools" } };
      case "server_down":
        return { status: "The server isn't answering. Nothing was sent.", tone: "bad", action: { kind: "check_again", label: "Check again" } };
      case "off_in_setup":
        return { status: "Off in this setup.", tone: "off", action: null };
      case "on": {
        const count = `${card.allowed_count} ${card.allowed_count === 1 ? "tool" : "tools"} allowed.`;
        // Only a card-managed server makes every send ask; an older server follows the approval setting, as before.
        const sends = card.sends_always_ask ? "Sends always ask you first." : "Sends ask you first when approvals are on.";
        return { status: `${count} ${sends}`, tone: "good", action: { kind: "change", label: "Change" } };
      }
    }
  })();
  // A packaged server is changed through its package; the card still shows where it stands.
  return card.packaged ? { ...view, action: null } : view;
}

/** Nothing says what an MCP tool does, so every tool on a card asks first (design question 13). */
export const MCP_TOOL_WORDS = "asks you first, every time";

/** Said before the card first takes over a server added elsewhere, which until then offered every tool. */
export const MCP_TAKE_OVER =
  "From now on, only the tools you pick here are available, and each one asks you first, every time.";

/** Plain lines for tools left off the card; empty when none were. */
export function mcpLeftOffLines(card: McpCard): string[] {
  const lines: string[] = [];
  const { name_collisions: collided, unshowable, look_alike } = card.left_off ?? { name_collisions: 0, unshowable: 0, look_alike: 0 };
  const tools = (count: number) => `${count} ${count === 1 ? "tool" : "tools"}`;
  if (collided) lines.push(`${tools(collided)} left off because their names collide. ${card.card_managed ? "They can't be allowed." : "They are still available until you choose tools here."}`);
  if (unshowable) lines.push(`${tools(unshowable)} left off because their names can't be shown plainly. ${card.card_managed ? "They can't be allowed." : "They are still available until you choose tools here."}`);
  if (look_alike) lines.push(`${tools(look_alike)} left off because their names can pass for letters of another script. ${card.card_managed ? "They can't be allowed." : "They are still available until you choose tools here."}`);
  return lines;
}
