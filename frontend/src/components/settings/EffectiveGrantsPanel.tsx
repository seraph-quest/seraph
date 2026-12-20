import { useCallback, useEffect, useRef, useState } from "react";
import { API_URL } from "../../config/constants";
import { apiFetch } from "../../lib/api";

type Grant = {
  grant_id: string; kind: string; capability_id?: string; record_id: string; boundary: string;
  purpose: string; source: string; destination: string; state: string;
  revision: number; expires_at: string | null; origin: string;
  stored_state?: string; blocked_reason?: string | null;
  affected_jobs: { job_id: string; state: string; kind: string }[];
  controls: string[]; limits: Record<string, unknown>;
};
type Inventory = { grants: Grant[]; unavailable: string[]; truncated: string[]; snapshot_digest: string };
type Pending = { grant_id: string; expected_revision: number; idempotency_key: string };
let requestSequence = 0;
function requestKey(): string {
  try {
    if (typeof globalThis.crypto?.randomUUID === "function") return globalThis.crypto.randomUUID();
    if (typeof globalThis.crypto?.getRandomValues === "function") {
      return Array.from(globalThis.crypto.getRandomValues(new Uint8Array(16)), value => value.toString(16).padStart(2, "0")).join("");
    }
  } catch { /* Gesture key only: server owner and revision remain authority. */ }
  return `grant-${Date.now().toString(36)}-${++requestSequence}-${Math.random().toString(36).slice(2)}`;
}

function object(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
function text(value: unknown): value is string { return typeof value === "string" && value.length <= 2048; }
function strings(value: unknown, max = 100): value is string[] { return Array.isArray(value) && value.length <= max && value.every(text); }
function validInventory(value: unknown): value is Inventory {
  if (!object(value) || !strings(value.unavailable) || !strings(value.truncated) || !text(value.snapshot_digest) || !Array.isArray(value.grants) || value.grants.length > 2048) return false;
  return value.grants.every(grant => object(grant)
    && ["grant_id", "kind", "record_id", "boundary", "purpose", "source", "destination", "state", "origin"].every(key => text(grant[key]))
    && Number.isSafeInteger(grant.revision) && Number(grant.revision) >= 0
    && (grant.expires_at === null || text(grant.expires_at))
    && (grant.capability_id === undefined || text(grant.capability_id))
    && (grant.stored_state === undefined || text(grant.stored_state))
    && (grant.blocked_reason == null || text(grant.blocked_reason))
    && strings(grant.controls, 4) && grant.controls.every(control => ["revoke", "deny", "host_local_reset"].includes(control))
    && object(grant.limits) && Object.keys(grant.limits).length <= 64
    && Object.entries(grant.limits).every(([name, item]) => text(name) && (item === null || text(item) || typeof item === "boolean" || (typeof item === "number" && Number.isFinite(item))))
    && Array.isArray(grant.affected_jobs) && grant.affected_jobs.length <= 100
    && grant.affected_jobs.every(job => object(job) && text(job.job_id) && text(job.state) && text(job.kind)));
}

// No clock decides when Seraph is too slow (#1368): a read on a busy host may
// take a while and still be right. The panel shows that it is waiting and the
// operator can stop waiting; only that choice aborts the request.
export const READ_STOPPED = "Stopped waiting for Seraph, so grants are not shown. Nothing was changed. Press Refresh grants to try again.";
export const REVOKE_STOPPED = "Stopped waiting for Seraph. The revocation is unconfirmed: press Refresh grants first to see whether it took effect, then retry this exact request only if it is still needed.";
async function request(path: string, controller: AbortController, init?: RequestInit) {
  try {
    const response = await apiFetch(`${API_URL}/api/extensions/effective-grants${path}`, { ...init, signal: controller.signal });
    // Stopping can also land while the body is still being read.
    const value = await response.json();
    if (!response.ok) throw new Error(`Authority readback failed (${response.status}). Refresh the owning adapter before retrying.`);
    if (path === "" ? !validInventory(value) : !object(value) || !["local_revocation_confirmed", "partial_failure", "already_consumed"].includes(String(value.status)) || !validInventory(value.readback) || (value.status === "partial_failure" && !text(value.local_state))) {
      throw new Error("Authority metadata is incomplete. Last confirmed state is retained; refresh before using controls.");
    }
    return value;
  } catch (cause) {
    // The browser's own text for an aborted request is "signal is aborted
    // without reason"; say what happened instead, whichever phase it hit.
    if (controller.signal.aborted) throw new Error(path === "" ? READ_STOPPED : REVOKE_STOPPED);
    throw cause;
  }
}

// A disconnected account is listed with this limit only while its reads still have files on disk.
const hasStoredResults = (grant: Grant) => grant.limits.stored_results_remaining !== undefined;

// The MCP row's allow list, as the backend bounded it (limits.allowed_tools).
const allowedTools = (grant: Grant) => typeof grant.limits.allowed_tools === "string" && grant.limits.allowed_tools
  ? grant.limits.allowed_tools : "none yet";

export function EffectiveGrantsPanel({ sessionId }: { sessionId: string | null }) {
  const [inventory, setInventory] = useState<Inventory | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [pending, setPending] = useState<Pending | null>(null);
  const generation = useRef(0);
  const inFlight = useRef<AbortController | null>(null);
  const refreshButton = useRef<HTMLButtonElement>(null);
  // Stop waiting disappears when the request ends; if it had focus, focus goes
  // to Refresh grants rather than being dropped on <body> (#1368).
  const stopHadFocus = useRef(false);
  useEffect(() => {
    if (loading || !stopHadFocus.current) return;
    stopHadFocus.current = false;
    const current = document.activeElement;
    if (!current || current === document.body) refreshButton.current?.focus();
  }, [loading]);
  const begin = () => { const controller = new AbortController(); inFlight.current = controller; return controller; };
  const load = useCallback(async () => {
    const version = ++generation.current;
    inFlight.current?.abort();
    const controller = new AbortController(); inFlight.current = controller;
    setLoading(true);
    try {
      const value = await request("", controller) as Inventory;
      if (version === generation.current) { setInventory(value); setError(null); }
    } catch (e) {
      if (version === generation.current) setError(e instanceof Error ? e.message : "Authority metadata unavailable");
    } finally { if (version === generation.current) setLoading(false); }
  }, []);
  useEffect(() => {
    setInventory(null); setPending(null); setStatus(null); setError(null);
    void load();
    return () => { generation.current += 1; inFlight.current?.abort(); };
  }, [load, sessionId]);
  async function revoke(grant: Grant, retry?: Pending) {
    const version = generation.current;
    const body = retry ?? { grant_id: grant.grant_id, expected_revision: grant.revision, idempotency_key: requestKey() };
    setPending(body); setLoading(true);
    try {
      const result = await request("/revoke", begin(), { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      if (version !== generation.current) return;
      setInventory(result.readback); setError(null);
      if (result.status === "already_consumed") {
        setStatus("The one-action approval was already consumed. Inspect its effect and readback; revocation cannot undo that action."); setPending(null);
      } else if (result.status === "partial_failure" && result.stored_results_remaining !== undefined) {
        // The exact request may be repeated, and after a reload a new one works too.
        const left = result.stored_results_remaining;
        const files = left === 0 ? "Its stored results are deleted." : `${typeof left === "number" ? `${left} stored result${left === 1 ? "" : "s"} could not be deleted` : "Seraph could not check whether stored results remain"}. Press Delete stored results to try again.`;
        setStatus(`Disconnected. ${files}${result.local_state === "blocked_cleanup" ? " Its saved credential may still be stored, because that cleanup failed. Remove Seraph's access in your Google account to make it useless." : ""}`);
        setPending(null);
      } else if (result.status === "partial_failure") {
        setStatus(`Local state: ${result.local_state}. External cleanup is unconfirmed. Retry this exact request and read adapter metadata.`);
      } else {
        setStatus("Local revocation confirmed. External account access was not universally revoked. Already contacted work may need reconciliation.");
        setPending(null);
      }
    } catch (e) {
      if (version === generation.current) setError(e instanceof Error ? e.message : "Revocation readback unavailable; retry the exact request");
    } finally { if (version === generation.current) setLoading(false); }
  }
  return <section aria-label="Permissions" className="cockpit-panel">
    <h2>Permissions</h2>
    <p>What Seraph may do for this login. Watching your sources, accounts or devices, sending data to a model, and changing things outside Seraph each need their own permission. Connecting an account or recovering old history grants none.</p>
    <button type="button" ref={refreshButton} disabled={loading} onClick={() => void load()}>Refresh grants</button>
    {loading && <button type="button" onFocus={() => { stopHadFocus.current = true; }} onBlur={event => {
      // Focus went elsewhere on purpose: forget it. A blur with no new target
      // can be the button being removed, which is exactly when focus must move.
      if (event.relatedTarget) stopHadFocus.current = false;
    }} onClick={() => inFlight.current?.abort()}>Stop waiting</button>}
    {error && <p role="alert">{error} {inventory && "Last confirmed view is stale and cannot authorize work."}</p>}
    {status && <p role="status">{status}</p>}
    {inventory?.unavailable.length ? <p role="alert">Unavailable: {inventory.unavailable.join(", ")}. Owner policy must be checked before dispatch.</p> : null}
    {inventory?.truncated.length ? <p role="status">Bounded inventory; inspect owning adapter for remaining records.</p> : null}
    {!inventory && loading && <p role="status">Loading grants…</p>}
    {inventory && !inventory.grants.length && <p>No grants in this login scope.</p>}
    {inventory?.grants.map(grant => <article key={grant.grant_id} className="cockpit-sublist-item">
      <p>Record reference: {grant.record_id} · Grant: {grant.grant_id}</p>
      <strong>{grant.boundary.replace(/_/g, " ")} · {grant.source} → {grant.destination}</strong>
      <p>{grant.capability_id} · {grant.purpose.replace(/_/g, " ")} · {grant.state} · revision {grant.revision}</p>
      {grant.kind === "mcp_server" && <p>Tools allowed on this server: {allowedTools(grant)}. Each one asks you first, every time.</p>}
      {grant.blocked_reason && <p>Blocked: {grant.blocked_reason.replace(/_/g, " ")} · stored state {grant.stored_state}</p>}
      <p>{grant.expires_at ? `Expires ${grant.expires_at}` : "No separate expiry; finite login and owner policy still apply"} · {grant.origin.replace(/_/g, " ")}</p>
      <p>Related work: {grant.affected_jobs.length ? grant.affected_jobs.map(job => `${job.kind} ${job.job_id}: ${job.state}`).join(" · ") : "none listed"}</p>
      {!!Object.keys(grant.limits).length && <p>Limits: {Object.entries(grant.limits).filter(([name, value]) => !(grant.kind === "mcp_server" && name === "allowed_tools") && ["string", "number", "boolean"].includes(typeof value)).map(([name, value]) => `${name.replace(/_/g, " ")}: ${String(value)}`).join(" · ")}</p>}
      {grant.kind === "approval" && grant.state === "consumed" && <p>Spent one-action receipt. Effect/readback is unconfirmed in this inventory; inspect its owning capability. Revocation cannot undo the action.</p>}
      {grant.controls.includes("host_local_reset") && <p>Host-local reset required before fresh pairing. Stop services and run scripts/reset-node-pairing.py for this adapter and exact revision {grant.revision}; no browser takeover is available.</p>}
      {grant.state === "blocked_configuration" && !grant.controls.includes("revoke") && <p>No revoke here: this policy's configuration is not ready, so there is nothing active to revoke. Fix it in Settings → Model.</p>}
      {(grant.controls.includes("revoke") || grant.controls.includes("deny")) && <button type="button" disabled={loading || !!error || (grant.state === "revoked" && !hasStoredResults(grant))} onClick={() => void revoke(grant, pending?.grant_id === grant.grant_id ? pending : undefined)}>
        {hasStoredResults(grant) && (grant.state === "revoked" || pending?.grant_id !== grant.grant_id) ? "Delete stored results" : pending?.grant_id === grant.grant_id ? "Retry exact revoke" : grant.kind.endsWith("_model") ? "Revoke source consent and transfer" : "Revoke local authority"}
      </button>}
    </article>)}
  </section>;
}
