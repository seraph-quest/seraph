import { useEffect, useRef, useState } from "react";
import { API_URL } from "../../config/constants";
import { apiFetch } from "../../lib/api";
import { AccountCard, cardButton, markLastSeen, markMaybeStale, useCardDetails, type CardState } from "./settingsLayout";

/** One allow-list entry: a port on this computer's loopback, or one local-network host (#1130 slice 3). */
export type AgentNetworkEntry =
  | { kind: "this_computer"; protocol: "tcp" | "udp"; port: number }
  | { kind: "local_network"; address: string };

export interface AgentNetworkAllowList {
  entries: AgentNetworkEntry[];
  effective_entries: AgentNetworkEntry[];
  inactive_entries: Array<{ entry: AgentNetworkEntry; reason: string }>;
  status: "active" | "empty" | "inactive";
  inactive_reason: string | null;
  inactive_detail: string | null;
  error_code: string | null;
  consent_note: string | null;
  refused_ports: number[];
}

const ENDPOINT = "/api/settings/agent-network-allowlist";

const INACTIVE_REASONS: Record<string, string> = {
  seraph_port: "it is one of Seraph's own ports",
  address_this_computer: "this address now belongs to this computer",
  host_addresses_unreadable: "this computer's own addresses could not be read, so no local-network host is trusted",
};

function recordOf(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : null;
}

function entryOf(value: unknown): AgentNetworkEntry | null {
  const record = recordOf(value);
  if (!record) return null;
  if (record.kind === "this_computer" && (record.protocol === "tcp" || record.protocol === "udp")
      && typeof record.port === "number" && Number.isInteger(record.port)) {
    return { kind: "this_computer", protocol: record.protocol, port: record.port };
  }
  if (record.kind === "local_network" && typeof record.address === "string") {
    return { kind: "local_network", address: record.address };
  }
  return null;
}

function entriesOf(value: unknown): AgentNetworkEntry[] {
  return Array.isArray(value) ? value.flatMap((item) => { const entry = entryOf(item); return entry ? [entry] : []; }) : [];
}

export function normalizeAgentNetworkAllowList(value: unknown): AgentNetworkAllowList | null {
  const record = recordOf(value);
  if (!record || !Array.isArray(record.entries)) return null;
  const status = record.status === "active" || record.status === "inactive" ? record.status : "empty";
  return {
    entries: entriesOf(record.entries),
    effective_entries: entriesOf(record.effective_entries),
    inactive_entries: Array.isArray(record.inactive_entries) ? record.inactive_entries.flatMap((item) => {
      const inactive = recordOf(item);
      const entry = entryOf(inactive?.entry);
      return entry && typeof inactive?.reason === "string" ? [{ entry, reason: inactive.reason }] : [];
    }) : [],
    status,
    inactive_reason: typeof record.inactive_reason === "string" ? record.inactive_reason : null,
    inactive_detail: typeof record.inactive_detail === "string" ? record.inactive_detail : null,
    error_code: typeof record.error_code === "string" ? record.error_code : null,
    consent_note: typeof record.consent_note === "string" ? record.consent_note : null,
    refused_ports: Array.isArray(record.refused_ports)
      ? record.refused_ports.filter((port): port is number => typeof port === "number") : [],
  };
}

export function entryLabel(entry: AgentNetworkEntry): string {
  return entry.kind === "this_computer"
    ? `127.0.0.1:${entry.port} (${entry.protocol.toUpperCase()}) on this computer`
    : `${entry.address} on your local network (all ports)`;
}

function sameEntry(left: AgentNetworkEntry, right: AgentNetworkEntry): boolean {
  return entryLabel(left) === entryLabel(right);
}

type DraftKind = "tcp" | "udp" | "local_network";

/** Parse the add form: the entry, or a message when the value cannot be one. */
export function draftEntry(kind: DraftKind, raw: string): AgentNetworkEntry | string {
  const value = raw.trim();
  if (kind === "local_network") {
    return /^\d{1,3}(\.\d{1,3}){3}$/.test(value) ? { kind: "local_network", address: value }
      : "Enter one IPv4 address, for example 192.168.1.50.";
  }
  const port = Number(value);
  return /^\d+$/.test(value) && port > 0 && port < 65536 ? { kind: "this_computer", protocol: kind, port }
    : "Enter a port from 1 to 65535.";
}

/** DOM ids under Details that the card's button can land on. */
export const AGENT_NETWORK_VALUE_ID = "agent-network-entry-value";
export const AGENT_NETWORK_INACTIVE_ID = "agent-network-inactive";

type AgentNetworkCard = CardState<"checking" | "unreadable" | "saved-unreadable" | "none" | "inactive" | "partly" | "active">;

const services = (count: number) => `${count} local service${count === 1 ? "" : "s"}`;

/**
 * The Agent network card (#1280, general rule): one plain line from the same
 * read the list uses. `loadFailed` says the latest read failed; `saveFailed`
 * that the latest save request did not go through (not a typo in the form).
 */
export function agentNetworkCard(status: AgentNetworkAllowList | null, loadFailed: boolean, saveFailed = false): AgentNetworkCard {
  if (!status) {
    return loadFailed
      ? { kind: "unreadable", status: "Seraph can't read the agent network list.", tone: "bad", action: "Try again", retry: true }
      : { kind: "checking", status: "Checking the agent network list…", tone: "off" };
  }
  const card = listCard(status);
  if (loadFailed) return markLastSeen(card);
  return saveFailed ? markMaybeStale(card) : card;
}

function listCard(status: AgentNetworkAllowList): AgentNetworkCard {
  if (status.error_code) {
    return {
      kind: "saved-unreadable", status: "The saved list can't be read, so nothing is allowed.", tone: "warn",
      detail: "Save the list again to replace it.", action: "Review", reveal: AGENT_NETWORK_VALUE_ID,
    };
  }
  if (status.entries.length === 0) {
    return { kind: "none", status: "Nothing allowed. Agent commands can't reach local services.", tone: "off" };
  }
  if (status.status === "inactive") {
    return {
      kind: "inactive", status: `${services(status.entries.length)} allowed, but not in effect right now.`, tone: "warn",
      detail: "The reason is under Details.", action: "Review", reveal: AGENT_NETWORK_INACTIVE_ID,
    };
  }
  const inactive = status.inactive_entries.length;
  if (inactive > 0) {
    return {
      kind: "partly", status: `${services(status.entries.length)} allowed. ${inactive} ${inactive === 1 ? "isn't" : "aren't"} in effect.`, tone: "warn",
      detail: "The reason is under Details.", action: "Review", reveal: AGENT_NETWORK_INACTIVE_ID,
    };
  }
  return { kind: "active", status: `${services(status.entries.length)} allowed.`, tone: "good" };
}

/**
 * Local services agent commands may reach (#1130 slice 3). Off by default:
 * a port on this computer's loopback or one host on the local network. Seraph
 * validates every save (its own ports are always refused); a change asks for
 * new approvals and applies to running agent networks at once.
 */
export function AgentNetworkAllowListPanel() {
  const mounted = useRef(true);
  const details = useCardDetails();
  const [saveFailed, setSaveFailed] = useState(false);
  const [status, setStatus] = useState<AgentNetworkAllowList | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [kind, setKind] = useState<DraftKind>("tcp");
  const [value, setValue] = useState("");

  async function load() {
    try {
      const response = await apiFetch(API_URL + ENDPOINT, { signal: AbortSignal.timeout(10_000) });
      if (!response.ok) throw new Error("Agent command network settings are unavailable (" + response.status + ").");
      const next = normalizeAgentNetworkAllowList(await response.json());
      if (!next) throw new Error("Agent command network settings response is invalid.");
      if (!mounted.current) return;
      setStatus(next);
      setLoadError(null);
      // A fresh read is the current state, so an earlier unknown save no longer leaves it in doubt.
      setSaveFailed(false);
    } catch (failure) {
      if (mounted.current) setLoadError(failure instanceof Error ? failure.message : "Settings are unavailable.");
    }
  }

  useEffect(() => {
    mounted.current = true;
    void load();
    return () => { mounted.current = false; };
  }, []);

  async function save(entries: AgentNetworkEntry[]) {
    if (saving) return;
    setSaving(true);
    setError(null);
    // Only a save that may have half-happened (no answer, a server error, or an
    // answer Seraph can't read) marks the card maybe out of date, and only a
    // save that went through clears that mark. A refused entry (422, or any
    // other 4xx) changed nothing, so it leaves the mark as it was.
    let unknownOutcome = true;
    try {
      const response = await apiFetch(API_URL + ENDPOINT, {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ entries }),
        signal: AbortSignal.timeout(30_000),
      });
      unknownOutcome = response.status >= 500;
      if (response.status === 422) {
        const detail = recordOf(recordOf(await response.json())?.detail);
        throw new Error(typeof detail?.message === "string" ? "Not saved: " + detail.message + "."
          : "Not saved: an entry is not allowed.");
      }
      if (unknownOutcome) throw new Error("It may not have saved (" + response.status + "); refresh before retrying.");
      if (!response.ok) throw new Error("Not saved (" + response.status + ").");
      unknownOutcome = true;
      const next = normalizeAgentNetworkAllowList(await response.json());
      if (!next) throw new Error("Saved; refresh to verify the current state.");
      unknownOutcome = false;
      if (!mounted.current) return;
      setStatus(next);
      setSaveFailed(false);
      setValue("");
    } catch (failure) {
      if (mounted.current) {
        setError(failure instanceof Error ? failure.message : "Not saved.");
        if (unknownOutcome) setSaveFailed(true);
      }
    } finally {
      if (mounted.current) setSaving(false);
    }
  }

  function add() {
    if (!status) return;
    const entry = draftEntry(kind, value);
    if (typeof entry === "string") {
      setError(entry);
      return;
    }
    if (status.entries.some((item) => sameEntry(item, entry))) {
      setError("That entry is already in the list.");
      return;
    }
    void save([...status.entries, entry]);
  }

  const inactiveReason = (entry: AgentNetworkEntry) =>
    status?.inactive_entries.find((item) => sameEntry(item.entry, entry))?.reason ?? null;

  const card = agentNetworkCard(status, loadError !== null, saveFailed);
  // The first entry the server says is not in effect, for the card's Review.
  const firstInactive = status?.entries.find((entry) => inactiveReason(entry) !== null) ?? null;

  return (
    <AccountCard label="Agent network" status={card.status} tone={card.tone} detail={card.detail}
      action={cardButton(card, details, () => void load())} details={details}>
    <div className="border border-retro-text/10 px-2 py-2 text-[9px]" data-testid="agent-network-allowlist-panel">
      <div className="mb-1 text-[10px] text-retro-text">Local services agent commands may reach</div>
      <div className="mb-1 text-retro-text/50">
        Agent commands run in a private network: they cannot reach Seraph, other services on this computer or your
        local network. Add only a service you want every agent command to use. A local-network host opens all of its
        ports. Seraph's own ports and its dev-server and ingress ports are always refused; never add another port
        that forwards to Seraph. A change asks for new approvals and applies to running agent
        networks at once (their open connections are reset).
      </div>
      {status?.error_code && (
        <div role="status" className="mb-1 text-yellow-400">
          The saved list is unreadable, so no local service is allowed. Save the list again to replace it.
        </div>
      )}
      {status?.status === "inactive" && (
        <div role="status" id={AGENT_NETWORK_INACTIVE_ID} tabIndex={-1} className="mb-1 text-yellow-400">
          Inactive: {status.inactive_detail ?? "agent commands have no internet on this host"}
        </div>
      )}
      {status && status.entries.length === 0 && <div className="mb-1 text-retro-text/60">None allowed (default).</div>}
      {status?.entries.map((entry) => {
        const reason = inactiveReason(entry);
        return (
          <div key={entryLabel(entry)} className="flex flex-wrap items-center gap-1 py-0.5 text-retro-text/70"
            {...(status.status !== "inactive" && firstInactive && sameEntry(firstInactive, entry) ? { id: AGENT_NETWORK_INACTIVE_ID, tabIndex: -1 } : {})}>
            <span className="text-retro-text">{entryLabel(entry)}</span>
            {reason && <span className="text-yellow-400">not in effect: {INACTIVE_REASONS[reason] ?? reason.replace(/_/g, " ")}</span>}
            <button type="button" disabled={saving} aria-label={"Remove " + entryLabel(entry)}
              onClick={() => void save(status.entries.filter((item) => !sameEntry(item, entry)))}
              className="border border-retro-text/20 px-1 text-retro-text/70 disabled:opacity-40">Remove</button>
          </div>
        );
      })}
      {status && (
        <div className="mt-1 flex flex-wrap items-center gap-1">
          <select aria-label="Allow-list entry kind" value={kind} disabled={saving}
            onChange={(event) => setKind(event.target.value as DraftKind)}
            className="border border-retro-text/20 bg-transparent px-1 text-retro-text/70">
            <option value="tcp">Port on this computer (TCP)</option>
            <option value="udp">Port on this computer (UDP)</option>
            <option value="local_network">Host on the local network</option>
          </select>
          <input id={AGENT_NETWORK_VALUE_ID} aria-label="Allow-list entry value" value={value} disabled={saving}
            placeholder={kind === "local_network" ? "192.168.1.50" : "11434"}
            onChange={(event) => setValue(event.target.value)}
            className="w-28 border border-retro-text/20 bg-transparent px-1 text-retro-text" />
          <button type="button" disabled={saving || !value.trim()} onClick={add}
            className="border border-retro-text/20 px-2 py-0.5 text-retro-text/70 disabled:opacity-40">
            {saving ? "Saving" : "Add"}
          </button>
        </div>
      )}
      {status?.consent_note && <div className="mt-1 text-retro-text/50">Approvals say: {status.consent_note}</div>}
      {status && status.refused_ports.length > 0 && (
        <div className="mt-1 text-retro-text/50">Always refused ports: {status.refused_ports.join(", ")}.</div>
      )}
      {loadError && (
        <div className="mt-1 text-yellow-400">
          {loadError}{status ? " Showing the last-known list." : ""}{" "}
          <button type="button" className="underline" onClick={() => void load()}>Retry</button>
        </div>
      )}
      {error && <div role="alert" className="mt-1 text-red-400">{error}</div>}
      {saveFailed && !loadError && (
        <button type="button" className="mt-1 underline text-retro-text/70" disabled={saving} onClick={() => void load()}>Refresh list</button>
      )}
    </div>
    </AccountCard>
  );
}
