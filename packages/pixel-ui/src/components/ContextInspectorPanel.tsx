import { useCallback, useEffect, useRef, useState } from "react";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import { BadgeTone, ButtonVariant, FrameVariant, PixelIconName } from "../types";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";

export enum ContextNodeKind {
  Goal = "goal",
  Task = "task",
  Decision = "decision",
  Constraint = "constraint",
  ArtifactRef = "artifact_ref",
}

export enum ContextBlockKind {
  User = "user",
  Assistant = "assistant",
  ToolCall = "tool_call",
  ToolResult = "tool_result",
  Step = "step",
  Error = "error",
  System = "system",
  FoldedSummary = "folded_summary",
  ContextGraph = "context_graph",
}

export interface ContextGraphNodeItem {
  node_id: string;
  kind: ContextNodeKind | string;
  summary: string;
  source_turn_index: number;
  source_message_id?: string | null;
  source_role?: string;
}

export interface FoldedSpanItem {
  span_id: string;
  start_turn_index: number;
  end_turn_index: number;
  message_ids: string[];
  turn_count: number;
  original_tokens: number;
  folded_tokens: number;
  summary: string;
  extracted_node_ids?: string[];
}

export interface ContextTurnBlockItem {
  kind: ContextBlockKind | string;
  content: string;
  token_count: number;
  turn_index?: number | null;
  message_id?: string | null;
  role?: string | null;
  tool_name?: string | null;
  span_id?: string | null;
  folded_turn_count?: number;
}

export interface SessionContextStatePayload {
  session_id: string;
  token_budget: number;
  estimated_tokens: number;
  active_turn_count: number;
  folded_turn_count: number;
  total_turn_count: number;
  within_budget: boolean;
  graph: {
    nodes: ContextGraphNodeItem[];
  };
  folded_spans: FoldedSpanItem[];
  blocks: ContextTurnBlockItem[];
}

export interface UnfoldedSpanTurnItem {
  turn_index: number;
  message_id?: string | null;
  role: string;
  content: string;
  created_at?: string | null;
  tool_used?: string | null;
}

export interface UnfoldedContextSpanPayload {
  session_id: string;
  span_id: string;
  turn_count: number;
  turns: UnfoldedSpanTurnItem[];
}

export interface ContextInspectorPanelProps {
  bridge: SeraphHostBridge;
  sessionId?: string | null;
  mobileLocked?: boolean;
}

function isAbortError(err: unknown): boolean {
  return (
    (err instanceof DOMException && err.name === "AbortError")
    || (typeof err === "object" && err !== null && (err as { name?: unknown }).name === "AbortError")
  );
}

function normalizeContextStatePayload(raw: unknown): SessionContextStatePayload | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  if (
    typeof obj.session_id !== "string"
    || typeof obj.token_budget !== "number"
    || typeof obj.estimated_tokens !== "number"
    || typeof obj.active_turn_count !== "number"
    || typeof obj.folded_turn_count !== "number"
  ) {
    return null;
  }
  const graphObj = obj.graph && typeof obj.graph === "object" ? (obj.graph as Record<string, unknown>) : null;
  const rawNodes = Array.isArray(graphObj?.nodes) ? graphObj.nodes : [];
  const rawSpans = Array.isArray(obj.folded_spans) ? obj.folded_spans : [];
  const rawBlocks = Array.isArray(obj.blocks) ? obj.blocks : [];

  const nodes = rawNodes.filter(
    (n): n is ContextGraphNodeItem =>
      Boolean(n && typeof n === "object" && typeof (n as ContextGraphNodeItem).node_id === "string" && typeof (n as ContextGraphNodeItem).summary === "string"),
  );
  const foldedSpans = rawSpans
    .filter(
      (s): s is FoldedSpanItem =>
        Boolean(s && typeof s === "object" && typeof (s as FoldedSpanItem).span_id === "string"),
    )
    .map((s) => ({
      ...s,
      message_ids: Array.isArray(s.message_ids) ? s.message_ids : [],
    }));
  const blocks = rawBlocks.filter(
    (b): b is ContextTurnBlockItem => Boolean(b && typeof b === "object" && typeof (b as ContextTurnBlockItem).content === "string"),
  );

  return {
    session_id: obj.session_id,
    token_budget: obj.token_budget,
    estimated_tokens: obj.estimated_tokens,
    active_turn_count: obj.active_turn_count,
    folded_turn_count: obj.folded_turn_count,
    total_turn_count:
      typeof obj.total_turn_count === "number"
        ? obj.total_turn_count
        : obj.active_turn_count + obj.folded_turn_count,
    within_budget:
      typeof obj.within_budget === "boolean"
        ? obj.within_budget
        : obj.estimated_tokens <= obj.token_budget,
    graph: { nodes },
    folded_spans: foldedSpans,
    blocks,
  };
}

function nodeKindTone(kind: ContextNodeKind | string): BadgeTone {
  switch (kind) {
    case ContextNodeKind.Goal:
      return BadgeTone.Ready;
    case ContextNodeKind.Constraint:
      return BadgeTone.Blocked;
    case ContextNodeKind.Decision:
      return BadgeTone.Working;
    case ContextNodeKind.Task:
      return BadgeTone.NeedsYou;
    case ContextNodeKind.ArtifactRef:
    default:
      return BadgeTone.Off;
  }
}

function nodeKindLabel(kind: ContextNodeKind | string): string {
  switch (kind) {
    case ContextNodeKind.Goal:
      return "Goal";
    case ContextNodeKind.Task:
      return "Task";
    case ContextNodeKind.Decision:
      return "Decision";
    case ContextNodeKind.Constraint:
      return "Constraint";
    case ContextNodeKind.ArtifactRef:
      return "Artifact";
    default:
      return String(kind);
  }
}

export function ContextInspectorPanel({
  bridge,
  sessionId,
  mobileLocked = true,
}: ContextInspectorPanelProps) {
  const [snapshotSessionId, setSnapshotSessionId] = useState<string | null>(
    () => bridge.getSnapshot().sessionId ?? null,
  );
  const [state, setState] = useState<SessionContextStatePayload | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [expandedSpanIds, setExpandedSpanIds] = useState<Record<string, boolean>>({});
  const [unfoldedBySpanId, setUnfoldedBySpanId] = useState<Record<string, UnfoldedContextSpanPayload>>({});
  const [unfoldLoadingBySpanId, setUnfoldLoadingBySpanId] = useState<Record<string, boolean>>({});
  const [unfoldErrorBySpanId, setUnfoldErrorBySpanId] = useState<Record<string, string | null>>({});
  const mountedRef = useRef(true);
  const loadGenRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const unfoldAbortRefs = useRef<Map<string, AbortController>>(new Map());

  const clearUnfoldedState = useCallback(() => {
    for (const controller of unfoldAbortRefs.current.values()) {
      controller.abort();
    }
    unfoldAbortRefs.current.clear();
    setExpandedSpanIds({});
    setUnfoldedBySpanId({});
    setUnfoldLoadingBySpanId({});
    setUnfoldErrorBySpanId({});
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      loadGenRef.current += 1;
      abortRef.current?.abort();
      abortRef.current = null;
      for (const controller of unfoldAbortRefs.current.values()) {
        controller.abort();
      }
      unfoldAbortRefs.current.clear();
    };
  }, []);

  useEffect(() => {
    setSnapshotSessionId(bridge.getSnapshot().sessionId ?? null);
    return bridge.subscribe(() => {
      if (mountedRef.current) {
        setSnapshotSessionId(bridge.getSnapshot().sessionId ?? null);
      }
    });
  }, [bridge]);

  const activeSessionId = sessionId !== undefined ? sessionId : snapshotSessionId;

  const loadContextState = useCallback(
    async (targetSessionId: string | null) => {
      abortRef.current?.abort();
      abortRef.current = null;
      clearUnfoldedState();
      const gen = ++loadGenRef.current;

      if (mobileLocked !== false || !targetSessionId) {
        if (mountedRef.current) {
          setState(null);
          setError(null);
          setLoading(false);
        }
        return;
      }

      const controller = new AbortController();
      abortRef.current = controller;
      setLoading(true);
      setError(null);
      try {
        const resp = await bridge.apiFetch(
          `/api/sessions/${encodeURIComponent(targetSessionId)}/context-state`,
          { cache: "no-store", signal: controller.signal },
        );
        if (!mountedRef.current || gen !== loadGenRef.current) return;
        if (!resp.ok) {
          setState(null);
          if (resp.status === 401 || resp.status === 403) {
            setError("Operator authorization is required to inspect this session's context.");
          } else if (resp.status === 404) {
            setError("Active session context was not found.");
          } else {
            setError(`Could not load session context state (HTTP ${resp.status}).`);
          }
          return;
        }
        const raw: unknown = await resp.json();
        if (!mountedRef.current || gen !== loadGenRef.current) return;
        const normalized = normalizeContextStatePayload(raw);
        if (!normalized) {
          setState(null);
          setError("Received malformed session context state payload.");
          return;
        }
        setState(normalized);
      } catch (err) {
        if (isAbortError(err) || !mountedRef.current || gen !== loadGenRef.current) return;
        setState(null);
        setError("Could not reach the backend to inspect session context.");
      } finally {
        if (mountedRef.current && gen === loadGenRef.current) {
          setLoading(false);
        }
      }
    },
    [bridge, clearUnfoldedState, mobileLocked],
  );

  useEffect(() => {
    void loadContextState(activeSessionId);
  }, [activeSessionId, loadContextState]);

  const handleToggleSpan = useCallback(
    async (spanId: string) => {
      if (!activeSessionId || mobileLocked !== false) return;
      const currentlyExpanded = Boolean(expandedSpanIds[spanId]);
      if (currentlyExpanded) {
        setExpandedSpanIds((prev) => ({ ...prev, [spanId]: false }));
        return;
      }

      setExpandedSpanIds((prev) => ({ ...prev, [spanId]: true }));
      if (unfoldedBySpanId[spanId]) {
        return;
      }

      unfoldAbortRefs.current.get(spanId)?.abort();
      const controller = new AbortController();
      unfoldAbortRefs.current.set(spanId, controller);
      const gen = loadGenRef.current;

      setUnfoldLoadingBySpanId((prev) => ({ ...prev, [spanId]: true }));
      setUnfoldErrorBySpanId((prev) => ({ ...prev, [spanId]: null }));
      try {
        const resp = await bridge.apiFetch(
          `/api/sessions/${encodeURIComponent(activeSessionId)}/context-spans/${encodeURIComponent(spanId)}`,
          { cache: "no-store", signal: controller.signal },
        );
        if (!mountedRef.current || gen !== loadGenRef.current || controller.signal.aborted) return;
        if (!resp.ok) {
          const msg =
            resp.status === 404
              ? "Folded span was not found or failed integrity check."
              : resp.status === 401 || resp.status === 403
                ? "Operator authorization is required to unfold this span."
                : `Could not unfold context span (HTTP ${resp.status}).`;
          setUnfoldErrorBySpanId((prev) => ({ ...prev, [spanId]: msg }));
          return;
        }
        const raw: unknown = await resp.json();
        if (!mountedRef.current || gen !== loadGenRef.current || controller.signal.aborted) return;
        const obj = raw && typeof raw === "object" ? (raw as Record<string, unknown>) : null;
        if (
          !obj
          || obj.span_id !== spanId
          || obj.session_id !== activeSessionId
          || !Array.isArray(obj.turns)
        ) {
          setUnfoldErrorBySpanId((prev) => ({ ...prev, [spanId]: "Received malformed unfolded span payload." }));
          return;
        }
        const resolvedSpanId = obj.span_id;
        const resolvedSessionId = obj.session_id;
        const turns: UnfoldedSpanTurnItem[] = [];
        for (const t of obj.turns) {
          if (
            !t
            || typeof t !== "object"
            || typeof (t as UnfoldedSpanTurnItem).turn_index !== "number"
            || typeof (t as UnfoldedSpanTurnItem).role !== "string"
            || typeof (t as UnfoldedSpanTurnItem).content !== "string"
          ) {
            setUnfoldErrorBySpanId((prev) => ({ ...prev, [spanId]: "Received malformed unfolded span payload." }));
            return;
          }
          turns.push(t as UnfoldedSpanTurnItem);
        }
        const resolvedTurnCount = typeof obj.turn_count === "number" ? obj.turn_count : turns.length;
        setUnfoldedBySpanId((prev) => ({
          ...prev,
          [spanId]: {
            session_id: resolvedSessionId,
            span_id: resolvedSpanId,
            turn_count: resolvedTurnCount,
            turns,
          },
        }));
      } catch (err) {
        if (controller.signal.aborted || isAbortError(err) || !mountedRef.current || gen !== loadGenRef.current) return;
        setUnfoldErrorBySpanId((prev) => ({
          ...prev,
          [spanId]: "Could not reach the backend to unfold this span.",
        }));
      } finally {
        if (unfoldAbortRefs.current.get(spanId) === controller) {
          unfoldAbortRefs.current.delete(spanId);
        }
        if (mountedRef.current && gen === loadGenRef.current) {
          setUnfoldLoadingBySpanId((prev) => ({ ...prev, [spanId]: false }));
        }
      }
    },
    [activeSessionId, bridge, expandedSpanIds, mobileLocked, unfoldedBySpanId],
  );

  const usagePercent =
    state && state.token_budget > 0
      ? Math.min(100, Math.round((state.estimated_tokens / state.token_budget) * 100))
      : 0;

  const statusTone = !state
    ? BadgeTone.Off
    : !state.within_budget
      ? BadgeTone.NeedsYou
      : state.folded_turn_count > 0
        ? BadgeTone.Working
        : BadgeTone.Ready;

  const statusLabel = !state
    ? "Idle"
    : !state.within_budget
      ? "Over Budget"
      : state.folded_turn_count > 0
        ? "Folded"
        : "Within Budget";

  return (
    <PixelFrame variant={FrameVariant.Gold} className="px-card" data-testid="context-inspector-panel">
      <div className="px-row-between">
        <div className="px-row-gap">
          <h3 className="px-title">Session Context Inspector</h3>
          {mobileLocked === false && activeSessionId ? (
            <PixelBadge tone={statusTone}>{statusLabel}</PixelBadge>
          ) : null}
        </div>
        {mobileLocked === false && activeSessionId ? (
          <PixelButton
            variant={ButtonVariant.Ghost}
            disabled={loading}
            onClick={() => void loadContextState(activeSessionId)}
          >
            <PixelIcon name={PixelIconName.Refresh} />
            <span>{loading ? "Refreshing..." : "Refresh"}</span>
          </PixelButton>
        ) : null}
      </div>

      {mobileLocked !== false ? (
        <div className="px-muted" data-testid="context-inspector-mobile-locked">
          Session context inspection is available on desktop/web host sessions.
        </div>
      ) : !activeSessionId ? (
        <div className="px-muted" data-testid="context-inspector-no-session">
          No active session selected. Open or start a chat session to inspect its live context graph and folded history.
        </div>
      ) : error ? (
        <div className="px-muted" role="alert" data-testid="context-inspector-error">
          {error}
        </div>
      ) : !state ? (
        <div className="px-muted" data-testid="context-inspector-loading">
          Loading session context...
        </div>
      ) : (
        <>
          <div className="px-list-item" data-testid="context-inspector-budget">
            <div className="px-row-between">
              <span className="px-label">Token Budget</span>
              <span className="px-muted">
                {state.estimated_tokens.toLocaleString()} / {state.token_budget.toLocaleString()} tokens ({usagePercent}%)
              </span>
            </div>
            <div
              role="progressbar"
              aria-label="Context token budget usage"
              aria-valuenow={usagePercent}
              aria-valuemin={0}
              aria-valuemax={100}
              style={{
                height: "6px",
                width: "100%",
                background: "rgba(255,255,255,0.08)",
                borderRadius: "2px",
                overflow: "hidden",
                marginTop: "6px",
              }}
            >
              <div
                style={{
                  height: "100%",
                  width: `${usagePercent}%`,
                  background: state.within_budget ? "var(--px-accent, #7ce38b)" : "var(--px-warn, #f5b971)",
                }}
              />
            </div>
            <div className="px-muted" style={{ marginTop: "6px" }}>
              {state.active_turn_count} active · {state.folded_turn_count} folded · {state.total_turn_count} total turns
            </div>
          </div>

          <div className="px-list-item" data-testid="context-inspector-graph">
            <div className="px-row-between">
              <span className="px-label">Session Context Graph</span>
              <span className="px-muted">{state.graph.nodes.length} nodes</span>
            </div>
            {state.graph.nodes.length === 0 ? (
              <div className="px-muted">No working goals, tasks, decisions, or constraints extracted yet.</div>
            ) : (
              <ul className="px-list">
                {state.graph.nodes.map((node) => (
                  <li key={node.node_id} className="px-list-item" data-testid={`context-graph-node-${node.node_id}`}>
                    <div className="px-row-between">
                      <PixelBadge tone={nodeKindTone(node.kind)}>{nodeKindLabel(node.kind)}</PixelBadge>
                      <span className="px-muted">turn {node.source_turn_index}</span>
                    </div>
                    <div>{node.summary}</div>
                  </li>
                ))}
              </ul>
            )}
          </div>

          <div className="px-list-item" data-testid="context-inspector-spans">
            <div className="px-row-between">
              <span className="px-label">Lossless Folded Spans</span>
              <span className="px-muted">{state.folded_spans.length} spans</span>
            </div>
            {state.folded_spans.length === 0 ? (
              <div className="px-muted">All turns are currently active; no history spans folded.</div>
            ) : (
              <ul className="px-list">
                {state.folded_spans.map((span) => {
                  const isExpanded = Boolean(expandedSpanIds[span.span_id]);
                  const isUnfolding = Boolean(unfoldLoadingBySpanId[span.span_id]);
                  const unfoldError = unfoldErrorBySpanId[span.span_id] ?? null;
                  const unfolded = unfoldedBySpanId[span.span_id] ?? null;
                  return (
                    <li key={span.span_id} className="px-list-item" data-testid={`context-folded-span-${span.span_id}`}>
                      <div className="px-row-between">
                        <strong>
                          Turns {span.start_turn_index}..{span.end_turn_index - 1} ({span.turn_count} turns)
                        </strong>
                        <div className="px-row-gap">
                          <span className="px-muted">
                            {span.original_tokens} -&gt; {span.folded_tokens} tokens · {span.message_ids.length} msgs
                          </span>
                          <PixelButton
                            variant={ButtonVariant.Ghost}
                            disabled={isUnfolding}
                            data-testid={`unfold-span-btn-${span.span_id}`}
                            onClick={() => void handleToggleSpan(span.span_id)}
                          >
                            <span>{isUnfolding ? "Loading..." : isExpanded ? "Hide turns" : "Unfold turns"}</span>
                          </PixelButton>
                        </div>
                      </div>
                      <div className="px-muted">{span.summary}</div>
                      {isExpanded ? (
                        <div className="px-sidebar-stack" data-testid={`unfolded-span-${span.span_id}`} style={{ marginTop: "6px" }}>
                          {isUnfolding ? (
                            <div className="px-muted">Loading redacted turns...</div>
                          ) : unfoldError ? (
                            <div className="px-muted" role="alert" data-testid={`unfold-span-error-${span.span_id}`}>
                              {unfoldError}
                            </div>
                          ) : unfolded ? (
                            unfolded.turns.length === 0 ? (
                              <div className="px-muted">No turns returned for this span.</div>
                            ) : (
                              <ul className="px-list">
                                {unfolded.turns.map((turn) => (
                                  <li
                                    key={`${span.span_id}:${turn.turn_index}`}
                                    className="px-list-item"
                                    data-testid={`unfolded-turn-${turn.turn_index}`}
                                  >
                                    <div className="px-row-between">
                                      <PixelBadge
                                        tone={
                                          turn.role === "user"
                                            ? BadgeTone.Ready
                                            : turn.role === "tool" || turn.role === "tool_call" || turn.role === "tool_result"
                                              ? BadgeTone.NeedsYou
                                              : BadgeTone.Working
                                        }
                                      >
                                        {turn.role}
                                      </PixelBadge>
                                      <span className="px-muted">turn {turn.turn_index}</span>
                                    </div>
                                    <div>{turn.content}</div>
                                  </li>
                                ))}
                              </ul>
                            )
                          ) : null}
                        </div>
                      ) : null}
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        </>
      )}
    </PixelFrame>
  );
}
