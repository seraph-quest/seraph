import { useEffect, useRef, useState } from "react";
import { API_URL } from "../../config/constants";
import { apiFetch } from "../../lib/api";
import { blockedRuntimeDomains, boardWorkerRuntimeDiagnosticLabel, boardWorkerRuntimeLabel, chatRuntimeDiagnosticLabel, chatRuntimeLabel, guardianRuntimeDiagnosticLabel, guardianRuntimeLabel, legacyRetirementLabel, lifecycleNeedsAction, lifecycleRuntimeDiagnosticLabel, lifecycleRuntimeLabel,
  lifecycleRuntimeOrUnavailable, normalizeBoardWorkerRuntime, normalizeChatRuntime, normalizeCordisRuntime, normalizeGuardianRuntime,
  normalizeLegacyRetirement, normalizeRuntimeDomains } from "../../lib/cordisRuntime";
import { adapterLabel, normalizeAdapterRuntime } from "../../lib/adapterRuntime";
import type { AdapterRuntime } from "../../lib/adapterRuntime";
import type { BoardWorkerRuntimeStatus, ChatRuntimeStatus, CordisRuntimeSnapshot, GuardianRuntimeStatus, LegacyRetirementStatus,
  LifecycleRuntimeStatus, RuntimeDomainStatus } from "../../lib/cordisRuntime";

const CHAT_DOMAIN = "seraph.agent-loop.v1";
const DELEGATION_DOMAIN = "seraph.delegation.v1";
const INTERFACE_ROLLBACK_ORDER = ["seraph.websocket.v1", "seraph.http.v1", "seraph.settings.v1"];

export function CordisRuntimePanel({ metadata, managed = false }: { metadata?: unknown; managed?: boolean }) {
  const [snapshot, setSnapshot] = useState<CordisRuntimeSnapshot | null>(null);
  const [chat, setChat] = useState<ChatRuntimeStatus | null>(null);
  const [guardian, setGuardian] = useState<GuardianRuntimeStatus | null>(null);
  const [boardWorkers, setBoardWorkers] = useState<BoardWorkerRuntimeStatus | null>(null);
  const [domains, setDomains] = useState<RuntimeDomainStatus[]>([]);
  const [lifecycle, setLifecycle] = useState<LifecycleRuntimeStatus[]>([]);
  const [adapters, setAdapters] = useState<AdapterRuntime | null>(null);
  const [retirement, setRetirement] = useState<LegacyRetirementStatus | null>(null);
  const [busy, setBusy] = useState(false), [error, setError] = useState<string | null>(null);
  const generation = useRef(0), controller = useRef<AbortController | null>(null);
  async function refresh() {
    controller.current?.abort(); const abort = new AbortController(); controller.current = abort;
    const version = ++generation.current; setBusy(true);
    const timeout = setTimeout(() => abort.abort(), 5000);
    try {
      const response = await apiFetch(`${API_URL}/api/runtime/status`, { signal: abort.signal });
      if (!response.ok) throw Error("Runtime metadata unavailable");
      const value: unknown = await response.json();
      const result = normalizeCordisRuntime(value && typeof value === "object" && "cordis_runtime" in value ? value.cordis_runtime : null);
      if (!result) throw Error("Cordis runtime metadata missing or invalid");
      const chatStatus = normalizeChatRuntime(value && typeof value === "object" && "chat_runtime" in value ? value.chat_runtime : null);
      const guardianStatus = normalizeGuardianRuntime(value && typeof value === "object" && "guardian_runtime" in value ? value.guardian_runtime : null);
      const domainRows = normalizeRuntimeDomains(value && typeof value === "object" && "runtime_domains" in value ? value.runtime_domains : null);
      const raw = value && typeof value === "object" ? value as Record<string, unknown> : {};
      const lifecycleRows = [lifecycleRuntimeOrUnavailable(raw.scheduler_runtime, "seraph.scheduler.v1"),
        lifecycleRuntimeOrUnavailable(raw.dispatch_runtime, "seraph.dispatch.v1")];
      const adapterStatus = normalizeAdapterRuntime(raw.adapter_runtime);
      const boardWorkerStatus = normalizeBoardWorkerRuntime(raw.board_worker_runtime);
      const retirementStatus = normalizeLegacyRetirement(raw.legacy_retirement);
      if (version === generation.current) { setRetirement(retirementStatus); setSnapshot(result); setChat(chatStatus); setGuardian(guardianStatus); setBoardWorkers(boardWorkerStatus); setDomains(domainRows); setLifecycle(lifecycleRows); setAdapters(adapterStatus); setError(null); }
    } catch { if (version === generation.current) setError("Cordis runtime metadata is unavailable. Last confirmed state remains visible; refresh after restoring the host. Artifact settings remain usable."); }
    finally { clearTimeout(timeout); if (version === generation.current) setBusy(false); }
  }
  useEffect(() => { if (!managed) void refresh(); return () => { ++generation.current; controller.current?.abort(); }; }, [managed]);
  // Managed mode (Settings, Diagnostics) gets host metadata from its parent, but the owner rows
  // the interface rollback (#1208) needs come only from runtime status: read them once on mount,
  // so the rollback is offered without a manual refresh. Host state stays the parent's.
  useEffect(() => {
    if (!managed) return () => {};
    const abort = new AbortController();
    void (async () => {
      try {
        const response = await apiFetch(`${API_URL}/api/runtime/status`, { signal: abort.signal });
        if (!response.ok) return;
        const value: unknown = await response.json();
        const rows = normalizeRuntimeDomains(value && typeof value === "object" && "runtime_domains" in value ? value.runtime_domains : null);
        // #1209: and the optional adapters, so a degraded one shows its fix here at once.
        const adapterStatus = normalizeAdapterRuntime(value && typeof value === "object" && "adapter_runtime" in value ? value.adapter_runtime : null);
        // #1144: and where task drafts run, so Settings shows it without a manual refresh.
        const boardWorkerStatus = normalizeBoardWorkerRuntime(value && typeof value === "object" && "board_worker_runtime" in value ? value.board_worker_runtime : null);
        // #1211: and the legacy owner retirement, which decides whether rollback buttons show.
        const retirementStatus = normalizeLegacyRetirement(value && typeof value === "object" && "legacy_retirement" in value ? value.legacy_retirement : null);
        if (!abort.signal.aborted) { setRetirement(current => current ?? retirementStatus); setBoardWorkers(current => current ?? boardWorkerStatus); setDomains(current => current.length > 0 ? current : rows); setAdapters(current => current ?? adapterStatus); }
      } catch { /* the rows stay empty; "Refresh Cordis host" reads them again */ }
    })();
    return () => abort.abort();
  }, [managed]);
  const [moving, setMoving] = useState(false), [moveError, setMoveError] = useState<string | null>(null);
  async function moveDomain(domain: string, target: "legacy" | "cordis", epoch: number): Promise<string | null> {
    const response = await apiFetch(`${API_URL}/api/runtime/composition/domains/${domain}/owner`, {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ target, expected_epoch: epoch, confirm_domain: domain }) });
    if (response.ok) return null;
    const detail: unknown = await response.json().catch(() => null);
    return detail && typeof detail === "object" && "detail" in detail && detail.detail && typeof detail.detail === "object"
      && "code" in detail.detail ? String(detail.detail.code) : `HTTP ${response.status}`;
  }
  async function moveChat(target: "legacy" | "cordis") {
    if (!chat || chat.owner_epoch === null) return;
    // Delegation depends on the chat loop (#1020): it rolls back before chat and cuts over after it,
    // so its owner row never reads Cordis while specialists run on the legacy orchestrator.
    const delegationRow = domains.find(item => item.domain === DELEGATION_DOMAIN);
    if (target === "legacy" && delegationRow !== undefined && delegationRow.epoch === null
        && (delegationRow.state === "unavailable" || (delegationRow.state === "blocked" && delegationRow.owner_kind === null))) {
      // An unreadable inventory: the rollback would be refused if delegation is Cordis-owned. A missing
      // or unseeded row is no dependent, so chat rolls back alone.
      setMoveError(`Delegation (${DELEGATION_DOMAIN}) state is unknown, so chat cannot roll back yet; refresh once the runtime inventory reads again.`);
      return;
    }
    const delegation = delegationRow?.epoch !== null ? delegationRow : undefined;
    const moveDelegation = delegation !== undefined && delegation.owner_kind !== target;
    const label = target === "legacy" ? "roll chat back to the legacy agent loop" : "cut chat over to the Cordis agent loop";
    const domainsText = moveDelegation ? (target === "legacy" ? `${DELEGATION_DOMAIN}, then ${CHAT_DOMAIN}` : `${CHAT_DOMAIN}, then ${DELEGATION_DOMAIN}`) : CHAT_DOMAIN;
    if (!window.confirm(`Confirm: ${label} (${domainsText}). In-flight turns must finish first.`)) return;
    setMoving(true); setMoveError(null);
    try {
      if (target === "legacy" && moveDelegation) {
        const refused = await moveDomain(DELEGATION_DOMAIN, "legacy", delegation.epoch as number);
        if (refused) { setMoveError(`Chat loop change refused: ${refused} (${DELEGATION_DOMAIN}); chat was not changed.`); return; }
      }
      const refused = await moveDomain(CHAT_DOMAIN, target, chat.owner_epoch);
      if (refused) {
        setMoveError(target === "legacy" && moveDelegation
          ? `Chat loop change refused: ${refused}. Delegation is already on legacy; refresh and roll chat back again.`
          : `Chat loop change refused: ${refused}`);
        return;
      }
      if (target === "cordis" && moveDelegation) {
        const delegationRefused = await moveDomain(DELEGATION_DOMAIN, "cordis", delegation.epoch as number);
        if (delegationRefused) setMoveError(`Chat is on Cordis, but delegation was refused: ${delegationRefused} (${DELEGATION_DOMAIN}); refresh and use "Cut delegation over to Cordis".`);
      }
    } catch { setMoveError("Chat loop change failed; refresh and try again."); }
    finally { setMoving(false); void refresh(); }
  }
  // #1208: interfaces an operator moved to Cordis, rolled back in dependency order
  // (WebSocket, then HTTP, then settings). The composition API is never gated.
  const cordisInterfaces = INTERFACE_ROLLBACK_ORDER.flatMap(domain => {
    const row = domains.find(item => item.domain === domain && item.owner_kind === "cordis" && item.epoch !== null);
    return row ? [row] : [];
  });
  async function rollInterfacesBack() {
    if (cordisInterfaces.length === 0) return;
    if (!window.confirm(`Confirm: roll the interfaces back to the legacy owner (${cordisInterfaces.map(item => item.domain).join(", then ")}).`)) return;
    setMoving(true); setMoveError(null);
    try {
      for (const row of cordisInterfaces) {
        const refused = await moveDomain(row.domain, "legacy", row.epoch as number);
        if (refused) { setMoveError(`Interface rollback refused: ${refused} (${row.domain}); refresh and try again.`); return; }
      }
    } catch { setMoveError("Interface rollback failed; refresh and try again."); }
    finally { setMoving(false); void refresh(); }
  }
  // #1211: after the retirement legacy is no longer a target; the server refuses it too.
  const legacyTarget = retirement?.state !== "retired";
  const retirementText = legacyRetirementLabel(retirement);
  const pendingDelegation = chat?.owner_kind === "cordis"
    ? domains.find(item => item.domain === DELEGATION_DOMAIN && item.owner_kind === "legacy" && item.epoch !== null)
    : undefined;
  async function cutDelegationOver() {
    if (!pendingDelegation) return;
    if (!window.confirm(`Confirm: cut delegation over to Cordis (${DELEGATION_DOMAIN}). In-flight turns must finish first.`)) return;
    setMoving(true); setMoveError(null);
    try {
      const refused = await moveDomain(DELEGATION_DOMAIN, "cordis", pendingDelegation.epoch as number);
      if (refused) setMoveError(`Delegation change refused: ${refused} (${DELEGATION_DOMAIN})`);
    } catch { setMoveError("Delegation change failed; refresh and try again."); }
    finally { setMoving(false); void refresh(); }
  }
  useEffect(() => {
    if (!managed) return;
    const result = normalizeCordisRuntime(metadata);
    if (result) { setSnapshot(result); setError(null); }
    else setError("Cordis runtime metadata is unavailable. Last confirmed state remains visible; refresh after restoring the host. Artifact settings remain usable.");
  }, [managed, metadata]);
  return <section aria-label="Runtime health" className="mb-3 rounded border border-retro-text/10 p-2 text-[10px]">
    <div className="flex items-center justify-between gap-2"><h3>Runtime health</h3><button type="button" disabled={busy} onClick={() => void refresh()}>{busy ? "Checking…" : "Refresh status"}</button></div>
    <p>Summary of Seraph&apos;s background services and scheduled work.</p>
    {chat && <p role="status" aria-label="Chat agent loop">{chatRuntimeLabel(chat)}</p>}
    {chat?.loop === "blocked" && chat.recovery && <p role="status">Chat fix: {chat.recovery}</p>}
    {guardian && <p role="status" aria-label="Guardian loop">{guardianRuntimeLabel(guardian)}</p>}
    {guardian?.loop === "blocked" && guardian.recovery && <p role="status">Scheduled work fix: {guardian.recovery}</p>}
    {boardWorkers && <p role="status" aria-label="Task draft loop">{boardWorkerRuntimeLabel(boardWorkers)}</p>}
    {boardWorkers?.loop === "blocked" && boardWorkers.recovery && <p role="status">Task draft fix: {boardWorkers.recovery}</p>}
    {lifecycle.length > 0 && <ul aria-label="Background service summary">
      {lifecycle.map(item => <li key={item.domain}>
        <span role="status">{lifecycleRuntimeLabel(item)}</span>
        {lifecycleNeedsAction(item) && item.recovery && <span> · fix: {item.recovery}</span>}
      </li>)}
    </ul>}
    {adapters?.managed && adapters.adapters.some(item => item.state !== "active") && <ul aria-label="Optional adapters not running">
      {adapters.adapters.filter(item => item.state !== "active").map(item => <li key={item.adapter}>
        <span role="status">{adapterLabel(item)}</span>{item.recovery && <span> · fix: {item.recovery}</span>}
      </li>)}
    </ul>}
    {adapters?.degraded && <p role="status">Some optional connections are paused; chat, goals, tasks, and settings keep working.</p>}
    {error && <p role="status" className="text-yellow-400">{error}</p>}
    {!snapshot && <p role="status">{busy ? "Loading host state…" : "Host state unavailable"}</p>}
    {(() => {
      const blockedCount = blockedRuntimeDomains(domains).length;
      const cleanupNeedsAttention = snapshot !== null && (snapshot.cleanup.state === "unknown" || snapshot.cleanup.state === "pending");
      const hostNotReady = snapshot !== null && snapshot.state !== "ready";
      if (!error && blockedCount === 0 && !hostNotReady && !cleanupNeedsAttention) return null;
      const parts: string[] = [];
      if (hostNotReady) parts.push("Some background services are not ready yet.");
      if (blockedCount > 0) parts.push(`${blockedCount} background component${blockedCount === 1 ? "" : "s"} need${blockedCount === 1 ? "s" : ""} attention.`);
      if (cleanupNeedsAttention) parts.push("A previous shutdown is still waiting for cleanup confirmation.");
      if (error) parts.push("Showing last confirmed status.");
      return <p role="status" data-testid="runtime-warning-summary" className="text-yellow-400">{parts.join(" ")} Open Advanced diagnostics for details.</p>;
    })()}
    {snapshot && !error && snapshot.state !== "ready" && snapshot.recovery && <p role="status">Fix: {snapshot.recovery}</p>}
    <details className="mt-2" data-testid="advanced-diagnostics">
      <summary className="cursor-pointer">Advanced diagnostics</summary>
      <div className="mt-2 space-y-1">
        <div className="flex items-center justify-between gap-2"><span>Cordis runtime host</span><button type="button" disabled={busy} onClick={() => void refresh()}>{busy ? "Checking host…" : "Refresh Cordis host"}</button></div>
        <p>This lifecycle host reports composition and cleanup. Chat runs on the agent loop its owner row names.</p>
        {chat && <p role="status">{chatRuntimeDiagnosticLabel(chat)}</p>}
        {retirementText && <p role="status" aria-label="Legacy owner retirement">{retirementText}</p>}
        {chat && chat.owner_epoch !== null && (chat.owner_kind === "cordis"
          ? legacyTarget && <button type="button" disabled={moving} onClick={() => void moveChat("legacy")}>Roll chat back to legacy</button>
          : chat.owner_kind === "legacy" && <button type="button" disabled={moving} onClick={() => void moveChat("cordis")}>Cut chat over to Cordis</button>)}
        {legacyTarget && cordisInterfaces.length > 0 && <button type="button" disabled={moving} onClick={() => void rollInterfacesBack()}>Roll interfaces back to legacy</button>}
        {pendingDelegation && <button type="button" disabled={moving} onClick={() => void cutDelegationOver()}>Cut delegation over to Cordis</button>}
        {moveError && <p role="status" className="text-yellow-400">{moveError}</p>}
        {guardian && <p role="status">{guardianRuntimeDiagnosticLabel(guardian)}</p>}
        {boardWorkers && <p role="status">{boardWorkerRuntimeDiagnosticLabel(boardWorkers)}</p>}
        {lifecycle.length > 0 && <ul aria-label="Scheduler and dispatch lifecycle">
          {lifecycle.map(item => <li key={item.domain}>
            <span role="status">{lifecycleRuntimeDiagnosticLabel(item)}</span>
            {lifecycleNeedsAction(item) && item.recovery && <span> · fix: {item.recovery}</span>}
            {item.last_transition && <span> · last transition {item.last_transition.status} → {item.last_transition.target}{item.last_transition.reason ? ` (${item.last_transition.reason})` : ""}</span>}
            {item.blocked_jobs.length > 0 && <span> · blocked jobs: {item.blocked_jobs.map(job => `${job.job_id} (${job.reason})`).join(", ")}</span>}
          </li>)}
        </ul>}
        {blockedRuntimeDomains(domains).length > 0 && <ul aria-label="Runtime domains needing action">
          {blockedRuntimeDomains(domains).map(item => <li key={item.domain}>{item.domain}: {item.state}{item.reason ? ` · ${item.reason}` : ""}{item.recovery ? ` · fix: ${item.recovery}` : ""}</li>)}
        </ul>}
        {snapshot && <>
          <p role="status">{error ? "Host readiness unknown · stale metadata" : `${snapshot.state}${snapshot.reason ? ` · ${snapshot.reason}` : ""}`}</p>
          <p>Readiness: {error ? "unknown" : snapshot.readiness.state} · last verified: {snapshot.readiness.checked_at === null ? "unavailable" : new Date(snapshot.readiness.checked_at).toISOString()}</p>
          <p>Profile: {snapshot.profile_id ?? "none"} · Cordis {snapshot.cordis_version} · Node {snapshot.node_version ?? "unavailable"}</p>
          <p>Composition: {snapshot.composition_digest ?? "unavailable"}</p><p>Package: {snapshot.package_digest ?? "unavailable"}</p>
          <ul>{snapshot.plugins.map(p => <li key={p.id}>{p.id}: {error ? "unknown · stale metadata" : `${p.state}${p.reason ? ` · ${p.reason}` : ""}`}</li>)}</ul>
          <p>Cleanup: {snapshot.cleanup.state} · process {snapshot.cleanup.process_reaped ? "reaped" : "unconfirmed"} · resources {snapshot.cleanup.resources_remaining ?? "unknown"} · Cordis disposal {snapshot.cleanup.cordis_disposal}</p>
          {(error || snapshot.state !== "ready") && <p>Dependent work stays blocked until mandatory services are ready. Restore the reviewed host build and supported Node profile, then refresh. Unknown cleanup requires reconciliation before restart.</p>}
        </>}
      </div>
    </details>
  </section>;
}
