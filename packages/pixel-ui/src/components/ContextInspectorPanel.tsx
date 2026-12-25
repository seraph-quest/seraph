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

export interface ContextInspectorPanelProps {
  bridge: SeraphHostBridge;
  sessionId?: string | null;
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

export function ContextInspectorPanel({ bridge, sessionId }: ContextInspectorPanelProps) {
  const [snapshotSessionId, setSnapshotSessionId] = useState<string | null>(
    () => bridge.getSnapshot().sessionId ?? null,
  );
  const [state, setState] = useState<SessionContextStatePayload | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const loadGenRef = useRef(0);

  useEffect(() => {
    setSnapshotSessionId(bridge.getSnapshot().sessionId ?? null);
    return bridge.subscribe(() => {
      setSnapshotSessionId(bridge.getSnapshot().sessionId ?? null);
    });
  }, [bridge]);

  const activeSessionId = sessionId !== undefined ? sessionId : snapshotSessionId;

  const loadContextState = useCallback(
    async (targetSessionId: string | null) => {
      const gen = ++loadGenRef.current;
      if (!targetSessionId) {
        setState(null);
        setError(null);
        setLoading(false);
        return;
      }
      setLoading(true);
      setError(null);
      try {
        const resp = await bridge.apiFetch(
          `/api/sessions/${encodeURIComponent(targetSessionId)}/context-state`,
          { cache: "no-store" },
        );
        if (gen !== loadGenRef.current) return;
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
        const payload = (await resp.json()) as SessionContextStatePayload;
        if (gen !== loadGenRef.current) return;
        setState(payload);
      } catch {
        if (gen !== loadGenRef.current) return;
        setState(null);
        setError("Could not reach the backend to inspect session context.");
      } finally {
        if (gen === loadGenRef.current) {
          setLoading(false);
        }
      }
    },
    [bridge],
  );

  useEffect(() => {
    void loadContextState(activeSessionId);
  }, [activeSessionId, loadContextState]);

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
          {activeSessionId ? <PixelBadge tone={statusTone}>{statusLabel}</PixelBadge> : null}
        </div>
        {activeSessionId ? (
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

      {!activeSessionId ? (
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
                {state.folded_spans.map((span) => (
                  <li key={span.span_id} className="px-list-item" data-testid={`context-folded-span-${span.span_id}`}>
                    <div className="px-row-between">
                      <strong>
                        Turns {span.start_turn_index}..{span.end_turn_index - 1} ({span.turn_count} turns)
                      </strong>
                      <span className="px-muted">
                        {span.original_tokens} -&gt; {span.folded_tokens} tokens · {span.message_ids.length} msgs
                      </span>
                    </div>
                    <div className="px-muted">{span.summary}</div>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </>
      )}
    </PixelFrame>
  );
}
