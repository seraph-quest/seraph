import { useCallback, useEffect, useRef, useState } from "react";
import type React from "react";
import { FirstResultSetup } from "./FirstResultSetup";
import { moveAttentionFocus } from "./AttentionList";
import "./CockpitHome.css";
import { Button, Card, EmptyState, Fold, LoadState } from "../ui";
import type { AttentionItem, AttentionOwner } from "../../lib/cockpitAttention";
import { fetchHomeContinuation, homeSections, HomeContinuationError, type HomeContinuation, type HomeItem, type HomeSectionKey, type HomeTarget } from "../../lib/homeContinuation";

export interface CockpitHomeProps {
  active?: boolean;
  authenticated?: boolean;
  onOpenSection: (section: "inbox" | "work" | "goals" | "library" | "connections" | "reports") => void;
  onOpenApprovals?: (approvalId?: string) => void;
  onOpenTask?: (taskId: string) => void;
  onOpenAttention?: (item: AttentionItem) => void;
  onOpenContinuation?: (target: HomeTarget, item: HomeItem, focusId: string) => void;
  owner?: AttentionOwner | null;
  focusAttentionId?: string | null;
  /** Called once Home has moved focus to the requested row, so the owner can
   * clear the request and a later re-read never moves focus again (#1368). */
  onAttentionFocused?: () => void;
  goalSummary?: { goalId: string; goalRevision: number; ownerSessionId: string; title?: string | null; status?: string | null; criterion?: string | null } | null;
  /** Pending approvals the shell's "Needs you" rail currently knows about;
   * null or absent when the shell has not confirmed its own list. */
  shellPendingApprovals?: number | null;
}
const labels: Record<HomeSectionKey, string> = { active_goals: "Active goals", programme_status: "Programme progress", task_next_actions: "Next steps", prepared_outputs: "Prepared results", approvals: "Pending approvals", blocked_items: "Recovery and Unknown work" };
export function continuationItemId(item: HomeItem): string {
  if (item.kind === "inbox_decision") return `inbox_decision:${item.inbox_id}:${item.inbox_revision}`;
  return `${item.kind}:${"task_id" in item ? `${item.task_id}:${"attempt_id" in item ? item.attempt_id : item.task_revision}` : "approval_id" in item ? item.approval_id : "programme_id" in item ? `${item.goal_id}:${item.programme_id}` : item.goal_id}`;
}
function description(item: HomeItem) {
  switch (item.kind) {
    case "active_goal": return `${item.title ?? "Goal title unavailable"} · Goal ${item.goal_id} · ${item.status} · revision ${item.goal_revision}`;
    case "inbox_decision": return `${item.title} · ${item.state}`;
    case "programme": return `Programme ${item.programme_id} · ${item.state.replace(/_/g, " ")}`;
    case "task_next_action": return `Task ${item.task_id} · ${item.status} · ${item.action.replace(/_/g, " ")}`;
    case "prepared_output": return `Task ${item.task_id} · result ${item.output_state}`;
    case "approval": return `Approval ${item.approval_id} · pending`;
    case "blocked_task": return `Task ${item.task_id} · ${item.reason_code.replace(/_/g, " ")}`;
    case "blocked_approval": return `Approval ${item.approval_id} · expired`;
    case "blocked_programme": return `Programme ${item.programme_id} · ${item.reason_code.replace(/_/g, " ")}`;
  }
}
// Human-first row presentation (#1172): a headline and one state line lead;
// identities, ISO timestamps and provenance move into a details disclosure.
const sentence = (value: string) => { const text = value.replace(/_/g, " "); return text.charAt(0).toUpperCase() + text.slice(1); };
export function relativeTime(value: string | null | undefined, now = Date.now()): string {
  if (!value) return "time unavailable";
  const at = Date.parse(value);
  if (!Number.isFinite(at)) return "time unavailable";
  const delta = at - now;
  const minutes = Math.round(Math.abs(delta) / 60_000);
  const span = minutes < 1 ? null : minutes < 60 ? `${minutes}m` : minutes < 48 * 60 ? `${Math.round(minutes / 60)}h` : `${Math.round(minutes / 1440)}d`;
  if (!span) return "just now";
  return delta < 0 ? `${span} ago` : `in ${span}`;
}
function TimeAgo({ value }: { value: string | null | undefined }) {
  return value ? <time dateTime={value} title={value}>{relativeTime(value)}</time> : <>time unavailable</>;
}
function headline(item: HomeItem): string {
  switch (item.kind) {
    case "active_goal": return item.title ?? "Goal title unavailable";
    case "inbox_decision": return item.title;
    case "programme": return "Goal programme";
    case "task_next_action": return item.action === "inspect_task" ? "Check task progress" : sentence(item.action);
    case "prepared_output": return item.output_state === "prepared" ? "Result ready to review" : item.output_state === "blocked" ? "Result blocked" : "Result status unknown";
    case "approval": return "Approval waiting";
    case "blocked_task": return sentence(item.reason_code);
    case "blocked_approval": return "Approval expired";
    case "blocked_programme": return sentence(item.reason_code);
  }
}
function stateLine(item: HomeItem) {
  const parts: React.ReactNode[] = [];
  if (item.kind === "active_goal") parts.push(item.status, item.due_at ? <>due <TimeAgo value={item.due_at} /></> : null);
  else if (item.kind === "inbox_decision") parts.push(item.state, <>expires <TimeAgo value={item.expires_at} /></>);
  else if (item.kind === "programme") parts.push(item.state.replace(/_/g, " "), item.next_digest_at ? <>next digest <TimeAgo value={item.next_digest_at} /></> : null);
  else if (item.kind === "task_next_action") parts.push(item.status, `priority ${item.priority}`, item.scheduled_at ? <>scheduled <TimeAgo value={item.scheduled_at} /></> : null);
  else if (item.kind === "approval") parts.push(item.expires_at ? <>expires <TimeAgo value={item.expires_at} /></> : "no expiry reported");
  parts.push(<>updated <TimeAgo value={item.source_at} /></>);
  if (item.ownership_access === "recovered_read_only") parts.push("read only");
  return parts.filter(Boolean).map((part, index) => <span key={index}>{index ? " · " : ""}{part}</span>);
}

export function CockpitHome(props: CockpitHomeProps) {
  return <OwnedHome key={`${props.owner?.principalId ?? ""}:${props.owner?.sessionId ?? ""}`} {...props} />;
}
function OwnedHome({ onOpenSection, onOpenApprovals, onOpenTask, onOpenAttention, onOpenContinuation, owner, focusAttentionId, onAttentionFocused, goalSummary, active = true, authenticated = true, shellPendingApprovals = null }: CockpitHomeProps) {
  const [snapshot, setSnapshot] = useState<HomeContinuation | null>(null);
  const [cursor, setCursor] = useState<string | null>(null);
  const [firstPage, setFirstPage] = useState(true);
  const firstPageRef = useRef(firstPage); firstPageRef.current = firstPage;
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [restartRequired, setRestartRequired] = useState(false);
  const [setupOpen, setSetupOpen] = useState(false);
  const snapshotRef = useRef(snapshot); snapshotRef.current = snapshot;
  const initialized = useRef(false);
  const controller = useRef<AbortController | null>(null);
  const surface = useRef<HTMLElement>(null);
  const setupRef = useRef<HTMLDivElement>(null);
  const focusSetupNext = useRef(false);
  const wasActive = useRef(active);
  // Focus moves to a Home row only when asked: a new focus request, or a
  // return to Home while one is set. A background re-read never moves focus
  // (#1368).
  const focusRequested = useRef(Boolean(focusAttentionId));
  const lastFocusId = useRef(focusAttentionId);
  // The cursor that produced the page on screen (null for the first page),
  // so a background re-read reads the same page again.
  const pageCursor = useRef<string | null>(null);
  // The shell's own approvals list is current; a snapshot that predates a new
  // approval must not say nothing is waiting (#1368).
  const shellApprovalsWaiting = (shellPendingApprovals ?? 0) > 0;
  const load = useCallback(async (nextCursor: string | null = null) => {
    controller.current?.abort();
    const active = new AbortController(); controller.current = active;
    setLoading(true);
    try {
      const result = await fetchHomeContinuation(active.signal, nextCursor);
      if (active.signal.aborted || controller.current !== active) return;
      if (nextCursor && snapshotRef.current && result.snapshot.as_of !== snapshotRef.current.as_of) throw new HomeContinuationError("continuation_stale", 409);
      // A confirmed blocked source is current truth, not a failed refresh.
      // In particular, absent stable identity must not freeze current Tasks.
      const partial = homeSections.some(key => result.snapshot[key].state === "degraded");
      if (!partial || !snapshotRef.current) { setSnapshot(result.snapshot); setCursor(result.nextCursor); setFirstPage(!nextCursor); pageCursor.current = nextCursor; }
      setError(partial ? "Some source metadata is unavailable. Existing confirmed metadata remains historical." : null); setRestartRequired(false);
    } catch (cause) {
      if (active.signal.aborted || controller.current !== active) return;
      setError(cause instanceof Error ? cause.message : "Home metadata unavailable.");
      setRestartRequired(cause instanceof HomeContinuationError && /continuation_(stale|expired|invalid)/.test(cause.code));
    } finally { if (!active.signal.aborted && controller.current === active) setLoading(false); }
  }, []);
  // Home stays mounted while another section is shown. Every return to Home
  // (inactive -> active) reads a new first page, so what it says is never only
  // as old as the first visit (#1368). A later page the operator paged to is
  // kept as it is (it never shows the calm state); Refresh or Restart reads
  // again. This runs before the first-load effect below, so the very first
  // activation loads once.
  useEffect(() => {
    const was = wasActive.current; wasActive.current = active;
    if (active && !was && focusAttentionId) focusRequested.current = true;
    if (active && !was && authenticated && initialized.current && firstPageRef.current) void load();
  }, [active, authenticated, load]);
  useEffect(() => {
    if (active && !authenticated) { setLoading(false); setError("Current operator ownership is unavailable. Sign in or restore the existing session."); return; }
    if (active && !initialized.current) { initialized.current = true; void load(); }
  }, [active, authenticated, load]);
  // Re-arm the first load after an unmount: React StrictMode (used by the dev
  // server) unmounts and remounts once, and the aborted first request used to
  // leave Home on "Refreshing..." forever (#1172).
  useEffect(() => () => { controller.current?.abort(); initialized.current = false; }, []);
  if (focusAttentionId !== lastFocusId.current) { lastFocusId.current = focusAttentionId; if (focusAttentionId) focusRequested.current = true; }
  useEffect(() => {
    if (!active || !focusAttentionId || !snapshot || !focusRequested.current) return;
    // Never take focus from something the operator is using elsewhere, such
    // as the chat composer. Focus left on <body>, inside Home, or inside a
    // section that is now hidden is free to move.
    const current = document.activeElement;
    const free = !current || current === document.body || surface.current?.contains(current) || Boolean(current.closest("[hidden]"));
    focusRequested.current = false;
    if (!free) return;
    const button = [...surface.current?.querySelectorAll<HTMLButtonElement>("[data-attention-id]") ?? []].find(entry => entry.dataset.attentionId === focusAttentionId);
    (button ?? surface.current)?.focus();
    onAttentionFocused?.();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [snapshot, focusAttentionId, active]);
  // Opening the first-result setup moves focus into it.
  useEffect(() => {
    if (setupOpen && focusSetupNext.current) { focusSetupNext.current = false; setupRef.current?.focus(); }
  }, [setupOpen]);
  // When the shell learns of a pending approval that this snapshot does not
  // list, read Home again. Triggered by the change in the shell's list, not by
  // a timer.
  useEffect(() => {
    if (!active || !shellApprovalsWaiting || !snapshotRef.current) return;
    // A later page cannot show new approvals (they arrive on the first page),
    // and re-reading it after its continuation expired would put Home into a
    // "Restart Home snapshot" error the operator never caused (#1368 review).
    if (pageCursor.current) return;
    if (snapshotRef.current.approvals.items.length === 0) void load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [shellPendingApprovals]);
  const open = (target: HomeTarget, item: HomeItem) => {
    const id = continuationItemId(item);
    if (onOpenContinuation) { onOpenContinuation(target, item, id); return; }
    if (target.kind === "inbox") {
      if (onOpenAttention) onOpenAttention({id, kind:"inbox", inboxId:target.inbox_id,title:description(item),reason:"Inspect the current Inbox decision",updatedAt:item.source_at,goalId:"goal_id" in item?item.goal_id:null,threadId:null,recoveryAction:null,readOnly:false,metadataConfirmed:!error,priority:4});
      else onOpenSection("inbox");
      return;
    }
    if (target.kind === "approval") { onOpenApprovals?.(target.approval_id); return; }
    if (target.kind === "task" || target.kind === "output") {
      if (onOpenAttention && owner) onOpenAttention({ id, kind: "task", taskId: target.task_id, title: description(item), reason: "Inspect current owning metadata", updatedAt: item.source_at, goalId: "goal_id" in item ? item.goal_id : null, threadId: null, recoveryAction: null, readOnly: item.ownership_access === "recovered_read_only", metadataConfirmed: !error, priority: 0 });
      else onOpenTask?.(target.task_id);
    }
  };
  const stale = Boolean(error && snapshot);
  // Calm first-run state (#1368): only when every section is confirmed empty.
  // A degraded, blocked or unavailable source is never folded into "nothing
  // needs you"; those keep the per-section cards and their own wording. Empty
  // rows only confirm "nothing" for the whole snapshot on its single page: a
  // later page, or a page with a continuation after it, says nothing about the
  // rest.
  const wholeSnapshot = firstPage && !cursor;
  const confirmedEmpty = Boolean(snapshot) && !error && wholeSnapshot && !shellApprovalsWaiting
    && homeSections.every(key => snapshot![key].state === "empty" && snapshot![key].items.length === 0);
  const setupToggle = <Button variant={confirmedEmpty ? "primary" : "secondary"} aria-expanded={setupOpen} aria-controls="cockpit-home-first-result-setup" onClick={() => { if (!setupOpen) focusSetupNext.current = true; setSetupOpen(value => !value); }}>{setupOpen ? "Hide first-result setup" : "Get your first result"}</Button>;
  const summaryMatches = !stale && goalSummary && owner && goalSummary.ownerSessionId===owner.sessionId
    && snapshot?.active_goals.items.some(item=>item.kind==="active_goal" && item.ownership_access==="current"
      && item.goal_id===goalSummary.goalId && item.goal_revision===goalSummary.goalRevision);
  const displaySummary = (value?:string|null) => value && value.length<=2048 ? value : "Unavailable";
  return <section ref={surface} tabIndex={-1} onKeyDown={moveAttentionFocus} className="cockpit-section-surface cockpit-home" data-testid="cockpit-home" aria-busy={loading}>
    <div className="cockpit-section-header"><div><div className="cockpit-eyebrow">HOME</div><h2>Continue your work</h2><p>What needs you, what Seraph is working on, and what is ready for you.</p></div>
      <Button disabled={loading || !authenticated} onClick={() => void load()}>{loading ? "Refreshing…" : restartRequired ? "Restart Home snapshot" : "Refresh Home"}</Button></div>
    <p className="cockpit-home-snapshot">{snapshot ? <>Updated <TimeAgo value={snapshot.as_of} /></> : loading ? "Loading…" : "Not loaded"}{stale ? " · last confirmed, refresh failed" : ""}</p>
    {error ? <LoadState state="error" error={<>{snapshot ? "Showing last confirmed metadata" : "Home metadata unavailable"} · {error}{restartRequired ? " · Restart to obtain a new snapshot. The original continuation was not renewed." : ""}</>} /> : null}
    {/* The section rail already lists every section. These shortcuts appear only
        when Home could not load at all, so the way onward is in the same place
        as the failure. */}
    {!snapshot && error ? <nav aria-label="Available cockpit controls"><Button onClick={() => onOpenSection("inbox")}>Open Inbox</Button><Button onClick={() => onOpenSection("work")}>Open Work</Button><Button onClick={() => onOpenSection("goals")}>Open Goals</Button><Button onClick={() => onOpenSection("library")}>Open Library</Button><Button onClick={() => onOpenSection("connections")}>Open Connections</Button><Button onClick={() => onOpenSection("reports")}>Open Reports</Button></nav> : null}
    {summaryMatches ? <Card as="article" className="cockpit-home-goal" aria-label="Selected Goal context" title={displaySummary(goalSummary.title)}><p>Status · {displaySummary(goalSummary.status)}</p><p>Criterion · {displaySummary(goalSummary.criterion)}</p><p>Current Goal context; inspect the Goal before execution.</p></Card> : goalSummary ? <p>Selected Goal context unavailable for this page or current revision.</p> : null}
    {confirmedEmpty ? <EmptyState as="article" className="cockpit-home-empty" aria-label="Nothing waiting"
      title={<>Nothing was waiting when Home updated <TimeAgo value={snapshot!.as_of} /></>}
      action={setupToggle}
      hint="Or ask Seraph in the conversation: set a goal, plan your day, or hand over a task.">
      <p>Next steps, approvals and finished results appear here as Seraph works. Home checks again each time you open it.</p>
    </EmptyState> : <div className="cockpit-home-grid">{(["task_next_actions", "approvals", "blocked_items", "active_goals", "programme_status", "prepared_outputs"] as const).map(key => {
      const section = snapshot?.[key];
      return <Card as="article" key={key} className={`cockpit-home-card${section?.state === "empty" && section.items.length === 0 ? " cockpit-home-card--empty" : ""}`} aria-label={labels[key]} title={key==="task_next_actions"?"Needs attention and next steps":labels[key]}>
        <p className="cockpit-home-muted">{section?.state === "ready" ? <>Up to date · <TimeAgo value={section.source_as_of} /></> : section?.state === "empty" ? (key === "approvals" && shellApprovalsWaiting ? "The Needs you list shows approvals this snapshot doesn't" : wholeSnapshot ? "Nothing waiting at last update" : "Nothing on this page") : section ? `Metadata ${section.state}` : "Metadata unavailable"}{stale ? " · last confirmed" : ""}</p>
        {section?.items.map(item => <div className="cockpit-home-continuation-item" key={continuationItemId(item)}>
          <button type="button" className="cockpit-home-row" data-attention-id={continuationItemId(item)} aria-label={`${headline(item)} — ${description(item)} · Inspect ${item.target.kind}`} onClick={() => open(item.target, item)}>
            <strong className="cockpit-home-row-title">{headline(item)}</strong>
            <span className="cockpit-home-row-state">{stateLine(item)}</span>
            <span className="cockpit-home-row-action">Inspect {item.target.kind} →</span>
          </button>
          <Fold className="cockpit-home-row-details" summary="Details" bodyClassName="cockpit-home-row-details-body">
          <p>{description(item)}</p>
          <p>Source · {item.source_at} · {item.ownership_access === "recovered_read_only" ? "Recovered history · read only" : "Current operator metadata"}</p>
          {item.kind === "prepared_output" ? <p>Attempt {item.attempt_id}. Physical output availability is checked by the owning inspector.</p> : null}
          {item.kind === "programme" ? <p>Next passive digest · {item.next_digest_at ?? "unavailable"}. This timing does not promise execution.</p> : null}
          {item.kind === "approval" ? <p>Expires · {item.expires_at ?? "unavailable"}</p> : null}
          {item.kind === "inbox_decision" ? <p>Decision revision {item.inbox_revision} · source metadata {item.source_availability} · snoozed until {item.snoozed_until ?? "not snoozed"} · expires {item.expires_at}. The Inbox inspector rechecks current evidence and allowed actions.</p> : null}
          {item.kind === "task_next_action" ? <p>Priority {item.priority} · scheduled {item.scheduled_at ?? "unscheduled"}</p> : null}
          {"method" in item ? <div aria-label="Historical method metadata"><p>{item.method?.status === "admitted" ? `Originally admitted method ${item.method.method_id} · version ${item.method.version} · ${item.method.lifecycle.replace(/_/g, " ")} · admitted ${item.method.admitted_at}` : item.method?.status === "baseline" ? "Originally admitted configured baseline" : "Historical method Unknown"}. This metadata does not establish execution readiness or measured improvement.</p>
            {item.method?.target ? <Button size="compact" onClick={() => open(item.method!.target!, item)}>Inspect original method and rollback controls</Button> : null}</div> : null}
          </Fold>
        </div>)}
        {key === "approvals" && shellApprovalsWaiting && section?.items.length === 0 && onOpenApprovals ? <p className="cockpit-home-card-onward"><Button size="compact" onClick={() => onOpenApprovals()}>Open approvals</Button></p> : null}
        {!section ? <p>Metadata unavailable. Existing cockpit controls remain available.</p> : section.items.length === 0 && section.state !== "empty" ? <p>Source metadata unavailable; absence of rows does not confirm empty work.</p> : null}
        {/* Home shows programme metadata only; the digests and decisions are read in the Inbox. */}
        {key === "programme_status" && section?.items.length ? <p className="cockpit-home-muted cockpit-home-card-onward">Programme digests and decisions are in the Inbox. <Button size="compact" onClick={() => onOpenSection("inbox")}>Open Inbox</Button></p> : null}
      </Card>;
    })}</div>}
    {cursor ? <Button disabled={loading || restartRequired || Boolean(error)} onClick={() => void load(cursor)}>Next Home page</Button> : null}
    <Fold className="cockpit-home-about" summary="About this snapshot"><p>Home is one local snapshot. Opening a row rechecks current ownership and permissions. At most 20 metadata items per page. Continuation keeps its original creation cutoff and five-minute or operator-session expiry. Each page rechecks current metadata; existing decisions may change. Refresh to include newly created work.</p></Fold>
    {confirmedEmpty ? null : setupToggle}
    {setupOpen ? <div id="cockpit-home-first-result-setup" ref={setupRef} tabIndex={-1} className="cockpit-home-setup"><FirstResultSetup onOpenSection={onOpenSection} onOpenTask={onOpenTask} /></div> : null}
  </section>;
}
