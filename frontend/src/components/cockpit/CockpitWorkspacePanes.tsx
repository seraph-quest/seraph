import type { Dispatch, SetStateAction } from "react";
import type { ArtifactActions } from "../../hooks/useArtifactActions";
import type { ArtifactLineage } from "../../hooks/useArtifactLineage";
import type { CapabilityActions } from "../../hooks/useCapabilityActions";
import type { CockpitData } from "../../hooks/useCockpitData";
import type { WorkflowRuns } from "../../hooks/useWorkflowRuns";
import type { useChatStore } from "../../stores/chatStore";
import type { CockpitSection } from "../../stores/cockpitLayoutStore";
import type { useQuestStore } from "../../stores/questStore";
import type { ChatMessage, GoalInfo } from "../../types";
import { CockpitPaneMessage } from "./CockpitPaneMessage";
import { DocumentReader } from "./DocumentReader";
import { TelegramCaptureControl } from "./TelegramCaptureControl";
import {
  ACTIVITY_LEDGER_FILTERS,
  activityCategoryLabel,
  activityGroupActionTarget,
  activityInspectorEntity,
} from "./activityLedgerModel";
import { continuityBoundaryParts, isPresenceReachBlocked, labelForRole } from "./cockpitViewHelpers";
import {
  activitySpendBucketLabel,
  canOpenLedgerThread,
  formatAge,
  formatContinuityLabel,
  formatUsd,
} from "./cockpitViewShared";
import type { GuardianContinuityIntervention, InspectorSelection } from "./cockpitViewTypes";
import type { CockpitCommands } from "./hooks/useCockpitCommands";
import type { CockpitContinuity } from "./hooks/useCockpitContinuity";
import type { OperatorDeepPanes } from "./hooks/useOperatorDeepPanes";
import type { DeepLoadRenderers } from "./hooks/usePaneCallbacks";
import type { ShellStatus } from "./hooks/useShellStatus";
import type { ArtifactRecord } from "./inspector";
import type { CockpitPaneId } from "./layouts";

/**
 * Stateless bodies of the cockpit's workspace windows. CockpitView keeps the window frames and
 * every piece of state; these components only render what they are given (#1529).
 */

type ChatState = ReturnType<typeof useChatStore.getState>;
type QuestState = ReturnType<typeof useQuestStore.getState>;

export interface SessionsPaneProps {
  clearSessionContinuity: ChatState["clearSessionContinuity"];
  newSession: ChatState["newSession"];
  sessionContinuity: ChatState["sessionContinuity"];
  sessionId: string | null;
  sessions: ChatState["sessions"];
  switchSession: ChatState["switchSession"];
}

/** Thread control and the saved sessions list. Moved verbatim from CockpitView (#1529). */
export function SessionsPane({
  clearSessionContinuity,
  newSession,
  sessionContinuity,
  sessionId,
  sessions,
  switchSession,
}: SessionsPaneProps) {
  return (
    <section className="cockpit-panel cockpit-panel--embedded">
      <div className="cockpit-session-helper">
        <div className="cockpit-key">thread control</div>
        <div className="cockpit-session-helper-row">
          <div className="cockpit-session-helper-text">
            Start fresh opens a blank thread and keeps earlier sessions in the list. Seraph names it after the first completed reply.
          </div>
          <button
            type="button"
            className="cockpit-feedback-button"
            onClick={() => newSession()}
          >
            Start fresh
          </button>
        </div>
      </div>
      <div className="cockpit-list">
        {sessions.slice(0, 8).map((session) => (
          <button
            key={session.id}
            className={`cockpit-session ${session.id === sessionId ? "active" : ""}`}
            onClick={() => {
              clearSessionContinuity(session.id);
              switchSession(session.id, "live");
            }}
          >
            <span className="cockpit-session-title">
              {session.title}
              {sessionContinuity[session.id] && (
                <span className="cockpit-session-badge">
                  {sessionContinuity[session.id] === "new_activity"
                    ? "new activity"
                    : sessionContinuity[session.id]}
                </span>
              )}
            </span>
            <span className="cockpit-session-meta">{formatAge(session.updated_at)}</span>
          </button>
        ))}
        {sessions.length === 0 && (
          <div className="cockpit-empty">No saved sessions yet.</div>
        )}
      </div>
    </section>
  );
}

export interface PrioritiesPaneProps {
  dashboard: QuestState["dashboard"];
  topGoals: string[];
}

/** Priority domains and the top active goals. Moved verbatim from CockpitView (#1529). */
export function PrioritiesPane({ dashboard, topGoals }: PrioritiesPaneProps) {
  return (
    <section className="cockpit-panel cockpit-panel--embedded">
      {dashboard ? (
        <div className="cockpit-domain-stack">
          {Object.entries(dashboard.domains).map(([domain, stat]) => (
            <div key={domain} className="cockpit-domain-row">
              <div className="cockpit-domain-label">{domain.replace("_", " ")}</div>
              <div className="cockpit-domain-bar">
                <div
                  className="cockpit-domain-fill"
                  style={{ width: `${stat.progress}%` }}
                />
              </div>
              <div className="cockpit-domain-value">{stat.progress}%</div>
            </div>
          ))}
        </div>
      ) : (
        <div className="cockpit-empty">Priority board unavailable.</div>
      )}
      <div className="cockpit-sublist">
        {topGoals.map((goal) => (
          <div key={goal} className="cockpit-sublist-item">
            {goal}
          </div>
        ))}
        {topGoals.length === 0 && <div className="cockpit-empty">No active priorities yet.</div>}
      </div>
    </section>
  );
}

export interface RecentOutputsPaneProps {
  activeGoalsForCockpit: GoalInfo[];
  artifactActions: ArtifactActions;
  artifactLineage: ArtifactLineage;
  artifacts: ArtifactRecord[];
  cockpitData: CockpitData;
  queueArtifactWorkflowDraft: CockpitCommands["queueArtifactWorkflowDraft"];
  queueComposerDraft: CockpitCommands["queueComposerDraft"];
  selectCockpitSection: (section: CockpitSection) => void;
  selectedInspector: InspectorSelection | null;
  setFocusTaskId: Dispatch<SetStateAction<string | null>>;
  setSelectedInspector: Dispatch<SetStateAction<InspectorSelection | null>>;
  wfRuns: WorkflowRuns;
}

/** Recent file outputs with their source runs and follow-ons. Moved verbatim from CockpitView (#1529). */
export function RecentOutputsPane({
  activeGoalsForCockpit,
  artifactActions,
  artifactLineage,
  artifacts,
  cockpitData,
  queueArtifactWorkflowDraft,
  queueComposerDraft,
  selectCockpitSection,
  selectedInspector,
  setFocusTaskId,
  setSelectedInspector,
  wfRuns,
}: RecentOutputsPaneProps) {
  return (
    <section className="cockpit-panel cockpit-panel--embedded">
      <DocumentReader
        goals={activeGoalsForCockpit}
        ownerPrincipalId={cockpitData.operatorAuth.principalId}
        ownerSessionId={cockpitData.operatorAuth.sessionId}
        onOpenTask={(taskId) => {
          setFocusTaskId(taskId);
          selectCockpitSection("work");
        }}
      />
      <div className="cockpit-list">
        {artifacts.map((artifact) => {
          const lineage = artifactLineage.resolveArtifactLineage(artifact);
          const sourceWorkflow = lineage.sourceWorkflow;
          const sourceFailure = artifactActions.artifactLatestFailureContext(artifact);
          const primaryRelatedOutput = artifactActions.artifactPrimaryRelatedOutput(artifact);
          const compatibleWorkflows = artifactActions.artifactCompatibleFollowOnWorkflows(artifact).slice(0, 1);
          return (
            <div key={artifact.id} className="cockpit-row">
              <button
                className={`cockpit-row-button ${
                  selectedInspector?.kind === "artifact" && selectedInspector.artifact.id === artifact.id
                    ? "active"
                    : ""
                }`}
                onClick={() => setSelectedInspector({ kind: "artifact", artifact })}
              >
                <div className="cockpit-row-header">
                  <span className="cockpit-role">{artifact.filePath}</span>
                  <span className="cockpit-row-age">{formatAge(artifact.createdAt)}</span>
                </div>
                <div className="cockpit-row-body">{artifact.summary}</div>
                <div className="cockpit-row-meta">
                  {artifact.source}
                  {sourceWorkflow ? ` · ${sourceWorkflow.workflowName} · ${wfRuns.workflowSupervisionLabel(sourceWorkflow)}` : ""}
                  {lineage.ambiguous ? ` · source ambiguous` : !sourceWorkflow ? ` · source unresolved` : ""}
                  {sourceFailure ? ` · failure context ready` : ""}
                  {primaryRelatedOutput ? ` · related ${primaryRelatedOutput.filePath}` : ""}
                  {compatibleWorkflows.length > 0 ? ` · ${compatibleWorkflows.length} follow-on ready` : ""}
                </div>
              </button>
              <div className="cockpit-feedback-row">
                <button
                  className="cockpit-feedback-button"
                  onClick={() =>
                    queueComposerDraft(
                      `Use the workspace file "${artifact.filePath}" as context for the next action.`,
                    )
                  }
                >
                  Use
                </button>
                <button
                  className="cockpit-feedback-button"
                  onClick={() => artifactActions.queueArtifactFollowOnPlan(artifact)}
                >
                  Draft Next Step
                </button>
                {sourceWorkflow && (
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => wfRuns.inspectWorkflowRun(sourceWorkflow)}
                  >
                    Open Source
                  </button>
                )}
                {sourceWorkflow && wfRuns.workflowCanContinue(sourceWorkflow) && (
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => wfRuns.continueWorkflowRun(sourceWorkflow)}
                  >
                    Continue Source
                  </button>
                )}
                {sourceFailure && (
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => artifactActions.queueWorkflowStepContext(sourceFailure.workflow, sourceFailure.step)}
                  >
                    Use Source Failure
                  </button>
                )}
                {primaryRelatedOutput && (
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => artifactActions.queueArtifactOutputComparison(artifact, primaryRelatedOutput.filePath)}
                  >
                    Compare Related
                  </button>
                )}
                {compatibleWorkflows.map((workflow) => (
                  <button
                    key={`${artifact.id}:outputs-pane:${workflow.name}`}
                    className="cockpit-feedback-button"
                    onClick={() =>
                      queueArtifactWorkflowDraft(
                        workflow,
                        artifact.filePath,
                        artifactActions.artifactSourceOutputSurfaceTypes(artifact),
                      )
                    }
                  >
                    Run {workflow.name}
                  </button>
                ))}
              </div>
            </div>
          );
        })}
        {artifacts.length === 0 && (
          <div className="cockpit-empty">No recent file outputs in the current audit window.</div>
        )}
      </div>
    </section>
  );
}

export interface LatestResponsePaneProps {
  isAgentBusy: boolean;
  latestResponse: ChatMessage | null;
}

/** The newest assistant output. Moved verbatim from CockpitView (#1529). */
export function LatestResponsePane({ isAgentBusy, latestResponse }: LatestResponsePaneProps) {
  return (
    <section className="cockpit-panel cockpit-panel--embedded cockpit-panel--response">
      {isAgentBusy && (
        <div className="cockpit-pending-response" aria-live="polite">
          <div className="cockpit-row-header">
            <span className="cockpit-role">status</span>
            <span className="cockpit-row-meta">agent responding</span>
          </div>
          <div className="cockpit-pending-copy">
            Seraph is responding
            <span className="cockpit-thinking-inline" aria-hidden="true">
              <span className="thinking-dot">.</span>
              <span className="thinking-dot">.</span>
              <span className="thinking-dot">.</span>
            </span>
          </div>
        </div>
      )}
      {latestResponse ? (
        <div className="cockpit-response-body">{latestResponse.content}</div>
      ) : (
        <div className="cockpit-empty cockpit-response-empty">
          No response yet. Send a message below to begin this thread.
        </div>
      )}
    </section>
  );
}

export interface ActivityLedgerPaneProps {
  activityFilter: OperatorDeepPanes["activityFilter"];
  activitySpendByCapabilityFamily: OperatorDeepPanes["activitySpendByCapabilityFamily"];
  activitySpendByRuntimePath: OperatorDeepPanes["activitySpendByRuntimePath"];
  activitySummary: OperatorDeepPanes["activitySummary"];
  capActions: CapabilityActions;
  knownSessionIds: Set<string>;
  loadActivityLedger: OperatorDeepPanes["loadActivityLedger"];
  openThread: CockpitCommands["openThread"];
  queueThreadDraft: CockpitCommands["queueThreadDraft"];
  renderDeepLoadButton: DeepLoadRenderers["renderDeepLoadButton"];
  renderDeepLoadState: DeepLoadRenderers["renderDeepLoadState"];
  sessionId: string | null;
  setActivityFilter: OperatorDeepPanes["setActivityFilter"];
  setSelectedInspector: Dispatch<SetStateAction<InspectorSelection | null>>;
  visibleActivityGroups: OperatorDeepPanes["visibleActivityGroups"];
  wfRuns: WorkflowRuns;
}

/** The activity ledger with spend, filters and grouped actions. Moved verbatim from CockpitView (#1529). */
export function ActivityLedgerPane({
  activityFilter,
  activitySpendByCapabilityFamily,
  activitySpendByRuntimePath,
  activitySummary,
  capActions,
  knownSessionIds,
  loadActivityLedger,
  openThread,
  queueThreadDraft,
  renderDeepLoadButton,
  renderDeepLoadState,
  sessionId,
  setActivityFilter,
  setSelectedInspector,
  visibleActivityGroups,
  wfRuns,
}: ActivityLedgerPaneProps) {
  return (
    <section className="cockpit-panel cockpit-panel--embedded">
      <div className="cockpit-ledger-toolbar">
        <div className="cockpit-ledger-summary">
          {renderDeepLoadButton("activity", "activity ledger", () => void loadActivityLedger())}
          <span className="cockpit-ledger-badge">{renderDeepLoadState("activity")}</span>
          <span className="cockpit-ledger-badge">
            spend {formatUsd(activitySummary?.llm_cost_usd ?? 0) ?? "$0.0000"}
          </span>
          <span className="cockpit-ledger-badge">
            {activitySummary?.user_triggered_llm_calls ?? 0} user llm
          </span>
          <span className="cockpit-ledger-badge">
            {activitySummary?.autonomous_llm_calls ?? 0} auto llm
          </span>
          <span className="cockpit-ledger-badge">
            {activitySummary?.failure_count ?? 0} failures
          </span>
          {activitySummary?.is_partial ? (
            <span className="cockpit-ledger-badge">
              partial {activitySummary.partial_sources?.join(", ") || "window"}
            </span>
          ) : null}
        </div>
        {activitySpendByCapabilityFamily.length > 0 ? (
          <div className="cockpit-ledger-summary">
            {activitySpendByCapabilityFamily.map((bucket) => (
              <span key={`family:${bucket.key}`} className="cockpit-ledger-badge">
                {activitySpendBucketLabel(bucket.key)} {formatUsd(bucket.cost_usd) ?? "$0.0000"} · {bucket.calls}x
              </span>
            ))}
          </div>
        ) : null}
        {activitySpendByRuntimePath.length > 0 ? (
          <div className="cockpit-ledger-summary">
            {activitySpendByRuntimePath.map((bucket) => (
              <span key={`runtime:${bucket.key}`} className="cockpit-ledger-badge">
                {bucket.key} {formatUsd(bucket.cost_usd) ?? "$0.0000"}
              </span>
            ))}
          </div>
        ) : null}
        <div className="cockpit-ledger-filter-row">
          {ACTIVITY_LEDGER_FILTERS.map((filter) => (
            <button
              key={filter}
              className={`cockpit-ledger-filter ${activityFilter === filter ? "active" : ""}`}
              onClick={() => setActivityFilter(filter)}
            >
              {activityCategoryLabel(filter)}
            </button>
          ))}
        </div>
      </div>
      <div className="cockpit-list">
	                {visibleActivityGroups.map((group) => {
	                  const actionTarget = activityGroupActionTarget(group);
	                  const actionTargetWorkflow = wfRuns.workflowRuns.find((item) => item.threadId === actionTarget.thread_id);
	                  return (
            <div key={group.key} className="cockpit-row cockpit-ledger-group">
              <button
                className="cockpit-row-button cockpit-ledger-parent"
                onClick={() =>
                  setSelectedInspector({
                    kind: "operator",
                    entity: activityInspectorEntity(group.lead),
                  })
                }
              >
                <div className="cockpit-ledger-line cockpit-ledger-line--primary">
                  <span className="cockpit-ledger-icon">{group.icon}</span>
                  <span className="cockpit-role">{group.title}</span>
                  <span className="cockpit-row-age">{formatAge(group.updatedAt)}</span>
                </div>
                <div className="cockpit-ledger-line cockpit-ledger-line--summary">{group.summary}</div>
                {group.detail ? (
                  <div className="cockpit-ledger-line cockpit-ledger-line--summary">{group.detail}</div>
                ) : null}
                <div className="cockpit-row-meta">{group.meta}</div>
              </button>
              {group.children.length > 0 && (
                <div className="cockpit-ledger-children">
                  {group.children.map((child) => {
                    const childItem = child.item;
                    return childItem ? (
                      <button
                        key={child.key}
                        className="cockpit-ledger-child"
                        onClick={() =>
                          setSelectedInspector({
                            kind: "operator",
                            entity: activityInspectorEntity(childItem),
                          })
                        }
                      >
                        <span className="cockpit-ledger-icon">{child.icon}</span>
                        <span className="cockpit-ledger-child-label">{child.label}</span>
                        <span className="cockpit-ledger-child-summary">{child.summary}</span>
                        <span className="cockpit-ledger-child-meta">{child.meta}</span>
                      </button>
                    ) : (
                      <div key={child.key} className="cockpit-ledger-child cockpit-ledger-child--static">
                        <span className="cockpit-ledger-icon">{child.icon}</span>
                        <span className="cockpit-ledger-child-label">{child.label}</span>
                        <span className="cockpit-ledger-child-summary">{child.summary}</span>
                        <span className="cockpit-ledger-child-meta">{child.meta}</span>
                      </div>
                    );
                  })}
                  {group.footer ? (
                    <div className="cockpit-ledger-footer">{group.footer}</div>
                  ) : null}
                </div>
              )}
	                      <div className="cockpit-feedback-row">
	                        {actionTarget.continue_message && (
	                          <button
	                            className="cockpit-feedback-button"
	                            onClick={() => {
	                              if (actionTargetWorkflow) {
	                                wfRuns.continueWorkflowRun(actionTargetWorkflow);
	                                return;
	                              }
	                              void queueThreadDraft(actionTarget.continue_message ?? "", actionTarget.thread_id);
	                            }}
	                          >
	                            Continue
	                          </button>
	                        )}
                {canOpenLedgerThread(actionTarget.thread_id, sessionId, knownSessionIds) && (
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => void openThread(actionTarget.thread_id)}
                  >
                    Open Thread
                  </button>
                )}
	                        {actionTarget.replay_draft && actionTarget.replay_allowed !== false && actionTargetWorkflow && (
	                          <button
	                            className="cockpit-feedback-button"
	                            onClick={() => void wfRuns.queueLiveWorkflowResumePlan(actionTargetWorkflow, {
	                              action: "replay",
	                              fallbackDraft: actionTarget.replay_draft,
	                              label: actionTargetWorkflow.workflowName,
	                            })}
	                          >
	                            Replay
                  </button>
                )}
                {actionTarget.recommended_actions?.length ? (
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => void capActions.runCapabilityActions(actionTarget.recommended_actions ?? [], actionTarget.title, actionTargetWorkflow)}
                  >
                    Repair
                  </button>
                ) : null}
              </div>
            </div>
          );
        })}
        {visibleActivityGroups.length === 0 && (
          <div className="cockpit-empty">No recent activity ledger entries for this filter.</div>
        )}
      </div>
    </section>
  );
}

export interface InterventionsPaneProps {
  feedbackState: CockpitCommands["feedbackState"];
  openThread: CockpitCommands["openThread"];
  recentInterventions: GuardianContinuityIntervention[];
  selectedInspector: InspectorSelection | null;
  sendFeedback: CockpitCommands["sendFeedback"];
  setSelectedInspector: Dispatch<SetStateAction<InspectorSelection | null>>;
}

/** Recent proactive interventions with feedback. Moved verbatim from CockpitView (#1529). */
export function InterventionsPane({
  feedbackState,
  openThread,
  recentInterventions,
  selectedInspector,
  sendFeedback,
  setSelectedInspector,
}: InterventionsPaneProps) {
  return (
    <section className="cockpit-panel cockpit-panel--embedded">
      <div className="cockpit-list">
        {recentInterventions.map((message) => (
          <div key={message.id} className="cockpit-row">
            <button
              className={`cockpit-row-button ${
                selectedInspector?.kind === "intervention" && selectedInspector.intervention.id === message.id
                  ? "active"
                  : ""
              }`}
              onClick={() => setSelectedInspector({ kind: "intervention", intervention: message })}
            >
              <div className="cockpit-row-header">
                <span className="cockpit-role">{message.intervention_type}</span>
                <span className="cockpit-row-age">{formatAge(message.updated_at)}</span>
              </div>
              <div className="cockpit-row-body">{message.content_excerpt}</div>
              <div className="cockpit-row-meta">
                {formatContinuityLabel(message.continuity_surface)} · {formatContinuityLabel(message.latest_outcome)}
                {message.thread_label
                  ? ` · ${message.thread_label}`
                  : message.thread_id
                    ? ` · thread ${message.thread_id.slice(0, 6)}`
                    : ""}
              </div>
            </button>
            {message.id && (
              <div className="cockpit-feedback-row">
                {(message.thread_id || message.session_id) && (
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => void openThread(message.thread_id ?? message.session_id)}
                  >
                    Open Thread
                  </button>
                )}
                <button
                  className="cockpit-feedback-button"
                  onClick={() => sendFeedback(message.id, "helpful")}
                >
                  Helpful
                </button>
                <button
                  className="cockpit-feedback-button"
                  onClick={() => sendFeedback(message.id, "not_helpful")}
                >
                  Not helpful
                </button>
                <span className="cockpit-feedback-status">
                  {feedbackState[message.id] ?? message.feedback_type ?? "unrated"}
                </span>
              </div>
            )}
          </div>
        ))}
        {recentInterventions.length === 0 && (
          <div className="cockpit-empty">No proactive interventions yet.</div>
        )}
      </div>
    </section>
  );
}

export interface AuditPaneProps {
  cockpitData: CockpitData;
  selectedInspector: InspectorSelection | null;
  setSelectedInspector: Dispatch<SetStateAction<InspectorSelection | null>>;
}

/** Audit events. Moved verbatim from CockpitView (#1529). */
export function AuditPane({ cockpitData, selectedInspector, setSelectedInspector }: AuditPaneProps) {
  return (
    <section className="cockpit-panel cockpit-panel--embedded">
      <div className="cockpit-list">
        {cockpitData.auditEvents.map((event) => (
          <button
            key={event.id}
            className={`cockpit-row-button ${
              selectedInspector?.kind === "audit" && selectedInspector.event.id === event.id
                ? "active"
                : ""
            }`}
            onClick={() => setSelectedInspector({ kind: "audit", event })}
          >
            <div className="cockpit-row-header">
              <span className="cockpit-role">{event.tool_name ?? event.event_type}</span>
              <span className="cockpit-row-age">{formatAge(event.created_at)}</span>
            </div>
            <div className="cockpit-row-body">{event.summary}</div>
            <div className="cockpit-row-meta">
              {event.event_type} · {event.risk_level} · {event.policy_mode}
            </div>
          </button>
        ))}
        {cockpitData.auditEvents.length === 0 && (
          <div className="cockpit-empty">No audit events available.</div>
        )}
      </div>
    </section>
  );
}

export interface TracePaneProps {
  recentTrace: ChatMessage[];
  selectedInspector: InspectorSelection | null;
  setSelectedInspector: Dispatch<SetStateAction<InspectorSelection | null>>;
}

/** The live tool and error trace. Moved verbatim from CockpitView (#1529). */
export function TracePane({ recentTrace, selectedInspector, setSelectedInspector }: TracePaneProps) {
  return (
    <section className="cockpit-panel cockpit-panel--embedded">
      <div className="cockpit-list">
        {recentTrace.map((message) => (
          <button
            key={message.id}
            className={`cockpit-row-button ${
              selectedInspector?.kind === "trace" && selectedInspector.message.id === message.id
                ? "active"
                : ""
            }`}
            onClick={() => setSelectedInspector({ kind: "trace", message })}
          >
            <div className="cockpit-row-header">
              <span className="cockpit-role">{labelForRole(message)}</span>
              <span className="cockpit-row-age">{formatAge(message.timestamp)}</span>
            </div>
            <div className="cockpit-row-body">{message.content}</div>
          </button>
        ))}
        {recentTrace.length === 0 && (
          <div className="cockpit-empty">No live tool or error trace yet.</div>
        )}
      </div>
    </section>
  );
}

export interface ConversationPaneProps {
  isAgentBusy: boolean;
  recentConversation: ChatMessage[];
}

/** The recent conversation. Moved verbatim from CockpitView (#1529). */
export function ConversationPane({ isAgentBusy, recentConversation }: ConversationPaneProps) {
  return (
    <section className="cockpit-panel cockpit-panel--embedded cockpit-chat-panel">
      <div className="cockpit-feed">
        {recentConversation.map((message) => (
          <CockpitPaneMessage key={message.id} message={message} label={labelForRole(message)} age={formatAge(message.timestamp)} />
        ))}
        {isAgentBusy && (
          <div className="cockpit-message cockpit-message--pending" aria-live="polite">
            <div className="cockpit-row-header">
              <span className="cockpit-role">status</span>
              <span className="cockpit-row-age">working</span>
            </div>
            <div className="cockpit-message-body cockpit-pending-copy">
              Seraph is responding
              <span className="cockpit-thinking-inline" aria-hidden="true">
                <span className="thinking-dot">.</span>
                <span className="thinking-dot">.</span>
                <span className="thinking-dot">.</span>
              </span>
            </div>
          </div>
        )}
        {recentConversation.length === 0 && (
          <div className="cockpit-empty">
            Fresh thread. Send a message below to start a new saved session.
          </div>
        )}
      </div>
    </section>
  );
}

export interface DesktopShellPaneProps {
  activeGoalsForCockpit: GoalInfo[];
  cockpitData: CockpitData;
  continuityImportedReach: CockpitContinuity["continuityImportedReach"];
  continuityPresenceSurfaces: CockpitContinuity["continuityPresenceSurfaces"];
  continuityRecoveryActions: CockpitContinuity["continuityRecoveryActions"];
  continuitySourceAdapters: CockpitContinuity["continuitySourceAdapters"];
  continuitySummary: CockpitContinuity["continuitySummary"];
  continuityThreads: CockpitContinuity["continuityThreads"];
  desktopContinuitySummary: ShellStatus["desktopContinuitySummary"];
  desktopNotifications: CockpitContinuity["desktopNotifications"];
  desktopRouteStatuses: CockpitContinuity["desktopRouteStatuses"];
  dismissAllDesktopNotifications: CockpitCommands["dismissAllDesktopNotifications"];
  dismissDesktopNotification: CockpitCommands["dismissDesktopNotification"];
  focusPane: (paneId: CockpitPaneId) => void;
  loadPresenceContinuity: CockpitContinuity["loadPresenceContinuity"];
  openThread: CockpitCommands["openThread"];
  presenceMetadataStale: ShellStatus["presenceMetadataStale"];
  presenceMetadataUnavailable: ShellStatus["presenceMetadataUnavailable"];
  queueComposerDraft: CockpitCommands["queueComposerDraft"];
  queueThreadDraft: CockpitCommands["queueThreadDraft"];
  queuedInsights: CockpitContinuity["queuedInsights"];
  recentInterventions: GuardianContinuityIntervention[];
  renderDeepLoadButton: DeepLoadRenderers["renderDeepLoadButton"];
  renderDeepLoadState: DeepLoadRenderers["renderDeepLoadState"];
  sendFeedback: CockpitCommands["sendFeedback"];
  sessionTitleById: Record<string, string>;
}

/** Desktop presence, continuity, alerts and queued follow-ups. Moved verbatim from CockpitView (#1529). */
export function DesktopShellPane({
  activeGoalsForCockpit,
  cockpitData,
  continuityImportedReach,
  continuityPresenceSurfaces,
  continuityRecoveryActions,
  continuitySourceAdapters,
  continuitySummary,
  continuityThreads,
  desktopContinuitySummary,
  desktopNotifications,
  desktopRouteStatuses,
  dismissAllDesktopNotifications,
  dismissDesktopNotification,
  focusPane,
  loadPresenceContinuity,
  openThread,
  presenceMetadataStale,
  presenceMetadataUnavailable,
  queueComposerDraft,
  queueThreadDraft,
  queuedInsights,
  recentInterventions,
  renderDeepLoadButton,
  renderDeepLoadState,
  sendFeedback,
  sessionTitleById,
}: DesktopShellPaneProps) {
  return (
    <section className="cockpit-panel cockpit-panel--embedded">
      <div className="cockpit-sublist">
        <TelegramCaptureControl ownerPrincipalId={cockpitData.operatorAuth.principalId} ownerSessionId={cockpitData.operatorAuth.sessionId} goals={activeGoalsForCockpit} />
        <div className="cockpit-operator-row">
          <span className="cockpit-key">continuity details</span>
          <span className="cockpit-operator-link">{renderDeepLoadState("presence")}</span>
          <div className="cockpit-operator-actions">
            {renderDeepLoadButton("presence", "presence continuity", () => void loadPresenceContinuity())}
          </div>
        </div>
        <div className="cockpit-sublist-item">
          {desktopContinuitySummary}
        </div>
        {continuitySummary && (
          <>
            <div className="cockpit-sublist-item">
              continuity {formatContinuityLabel(continuitySummary.continuity_health)} · threads {continuitySummary.actionable_thread_count} · ambient {continuitySummary.ambient_item_count}
            </div>
            <div className="cockpit-sublist-item">
              alerts {continuitySummary.pending_notification_count} · queued {continuitySummary.queued_insight_count} · degraded routes {continuitySummary.degraded_route_count}
              {continuitySummary.degraded_source_adapter_count ? ` · adapters ${continuitySummary.degraded_source_adapter_count} degraded` : ""}
              {continuitySummary.attention_presence_surface_count ? ` · presence ${continuitySummary.attention_presence_surface_count} attention` : ""}
              {continuitySummary.attention_family_count ? ` · imported ${continuitySummary.attention_family_count} attention` : ""}
              {continuitySummary.recommended_focus ? ` · focus ${continuitySummary.recommended_focus}` : ""}
            </div>
          </>
        )}
        {continuitySourceAdapters?.summary && (
          <div className="cockpit-sublist-item">
            typed adapters {continuitySourceAdapters.summary.ready_adapter_count}/{continuitySourceAdapters.summary.adapter_count} ready
            {continuitySourceAdapters.summary.authenticated_adapter_count
              ? ` · authenticated ${continuitySourceAdapters.summary.authenticated_ready_adapter_count}/${continuitySourceAdapters.summary.authenticated_adapter_count}`
              : ""}
          </div>
        )}
        {continuityImportedReach?.summary && (
          <div className="cockpit-sublist-item">
            imported reach {continuityImportedReach.summary.active_family_count}/{continuityImportedReach.summary.family_count} active
            {continuityImportedReach.summary.attention_family_count
              ? ` · ${continuityImportedReach.summary.attention_family_count} attention`
              : ""}
          </div>
        )}
        {continuityPresenceSurfaces?.summary && (
          <div className="cockpit-sublist-item">
            presence {continuityPresenceSurfaces.summary.ready_surface_count}/{continuityPresenceSurfaces.summary.surface_count} ready
            {continuityPresenceSurfaces.summary.attention_surface_count
              ? ` · ${continuityPresenceSurfaces.summary.attention_surface_count} attention`
              : ""}
            {continuityPresenceSurfaces.summary.paired_surface_count
              ? ` · ${continuityPresenceSurfaces.summary.paired_surface_count} paired`
              : ""}
            {continuityPresenceSurfaces.summary.unpaired_surface_count
              ? ` · ${continuityPresenceSurfaces.summary.unpaired_surface_count} unpaired`
              : ""}
            {continuityPresenceSurfaces.summary.revoked_surface_count
              ? ` · ${continuityPresenceSurfaces.summary.revoked_surface_count} revoked`
              : ""}
            {continuityPresenceSurfaces.summary.blocked_device_surface_count
              ? ` · ${continuityPresenceSurfaces.summary.blocked_device_surface_count} blocked reach`
              : ""}
          </div>
        )}
        {continuityPresenceSurfaces?.surfaces.slice(0, 2).map((surface) => (
          <div key={surface.id} className="cockpit-sublist-item">
            {surface.label}: {formatContinuityLabel(surface.status)}
            {surface.package_label ? ` · ${surface.package_label}` : ""}
            {continuityBoundaryParts(surface).length ? ` · ${continuityBoundaryParts(surface).join(" · ")}` : ""}
            {surface.last_seen_at ? ` · last seen ${surface.last_seen_at}` : ""}
            {surface.spool_count ? ` · spool ${surface.spool_count}` : ""}
            {surface.recovery_state ? ` · recovery ${formatContinuityLabel(surface.recovery_state)}` : ""}
            {surface.repair_hint ? ` · ${surface.repair_hint}` : surface.follow_up_hint ? ` · ${surface.follow_up_hint}` : ""}
          </div>
        ))}
        {desktopRouteStatuses.map((route) => (
          <div key={route.route} className="cockpit-sublist-item">
            {route.label}: {formatContinuityLabel(route.status)}
            {route.selected_transport ? ` via ${formatContinuityLabel(route.selected_transport)}` : ""}
            {route.repair_hint ? ` · ${route.repair_hint}` : ""}
          </div>
        ))}
      </div>
      <div className="cockpit-list">
        {continuityRecoveryActions.slice(0, 8).map((action) => (
          <div key={action.id} className="cockpit-row">
            <div className="cockpit-row-header">
              <span className="cockpit-role">{action.label}</span>
              <span className="cockpit-row-age">{formatContinuityLabel(action.status)}</span>
            </div>
            <div className="cockpit-row-body">{action.detail}</div>
            <div className="cockpit-row-meta">
              {formatContinuityLabel(action.surface)}
              {continuityBoundaryParts(action).length ? ` · ${continuityBoundaryParts(action).join(" · ")}` : ""}
              {action.repair_hint ? ` · ${action.repair_hint}` : ""}
            </div>
            <div className="cockpit-feedback-row">
              {action.continue_message && (
                <button
                  className="cockpit-feedback-button"
                  onClick={() => void queueThreadDraft(action.continue_message ?? action.detail, action.thread_id ?? undefined)}
                >
                  Continue
                </button>
              )}
              {action.open_thread_available && action.thread_id && (
                <button
                  className="cockpit-feedback-button"
                  onClick={() => void openThread(action.thread_id)}
                >
                  Open Thread
                </button>
              )}
              {action.kind === "reach_repair" && (
                <button
                  className="cockpit-feedback-button"
                  onClick={() => queueComposerDraft(`Review ${action.label.toLowerCase()}: ${action.detail}${action.repair_hint ? ` Repair hint: ${action.repair_hint}` : ""}`)}
                >
                  Draft repair
                </button>
              )}
              {(action.kind === "source_adapter_repair" || action.kind === "imported_reach_attention" || action.kind === "presence_repair") && (
                <>
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => queueComposerDraft(`Review ${action.label.toLowerCase()}: ${action.detail}${action.repair_hint ? ` Repair hint: ${action.repair_hint}` : ""}`)}
                  >
                    Draft repair
                  </button>
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => focusPane("operator_surface_pane")}
                  >
                    Operator
                  </button>
                </>
              )}
              {action.kind === "presence_follow_up" && (
                <>
                  {isPresenceReachBlocked(action) ? (
                    <span className="cockpit-feedback-status">follow-up blocked</span>
                  ) : (
                    <button
                      className="cockpit-feedback-button"
                      onClick={() => queueComposerDraft(action.continue_message ?? `Plan follow-up for ${action.label.toLowerCase()}: ${action.detail}`)}
                    >
                      Draft follow-up
                    </button>
                  )}
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => focusPane("operator_surface_pane")}
                  >
                    Operator
                  </button>
                </>
              )}
            </div>
          </div>
        ))}
        {continuityThreads.slice(0, 3).map((thread) => (
          <div key={thread.id} className="cockpit-row">
            <div className="cockpit-row-header">
              <span className="cockpit-role">{thread.thread_label ?? (thread.thread_id ? `thread ${thread.thread_id.slice(0, 6)}` : "ambient follow-up")}</span>
              <span className="cockpit-row-age">{thread.latest_updated_at ? formatAge(thread.latest_updated_at) : formatContinuityLabel(thread.primary_surface)}</span>
            </div>
            <div className="cockpit-row-body">{thread.summary}</div>
            <div className="cockpit-row-meta">
              {thread.surfaces.map((surface) => formatContinuityLabel(surface)).join(" · ")}
              {thread.continuation_mode ? ` · ${formatContinuityLabel(thread.continuation_mode)}` : ""}
            </div>
            <div className="cockpit-feedback-row">
              {thread.continue_message && (
                <button
                  className="cockpit-feedback-button"
                  onClick={() => void queueThreadDraft(thread.continue_message ?? thread.summary, thread.thread_id ?? undefined)}
                >
                  Continue
                </button>
              )}
              {thread.open_thread_available && thread.thread_id && (
                <button
                  className="cockpit-feedback-button"
                  onClick={() => void openThread(thread.thread_id)}
                >
                  Open Thread
                </button>
              )}
            </div>
          </div>
        ))}
        {desktopNotifications.slice(0, 3).map((notification) => (
          <div key={notification.id} className="cockpit-row">
            <div className="cockpit-row-header">
              <span className="cockpit-role">{notification.title}</span>
              <span className="cockpit-row-age">{formatAge(notification.created_at)}</span>
            </div>
            <div className="cockpit-row-body">{notification.body}</div>
            <div className="cockpit-row-meta">
              {notification.surface ?? "notification"}
              {notification.continuation_mode ? ` · ${notification.continuation_mode.replace(/_/g, " ")}` : ""}
              {(notification.thread_label ?? (notification.thread_id ? sessionTitleById[notification.thread_id] : null))
                ? ` · ${notification.thread_label ?? sessionTitleById[notification.thread_id ?? ""]}`
                : notification.thread_id
                  ? ` · thread ${notification.thread_id.slice(0, 6)}`
                  : ""}
            </div>
            <div className="cockpit-feedback-row">
              <button
                className="cockpit-feedback-button"
                onClick={() =>
                  void queueThreadDraft(
                    notification.resume_message
                      || `Follow up on this desktop alert: ${notification.body}`,
                    notification.thread_id ?? notification.session_id,
                  )
                }
              >
                Continue
              </button>
              {(notification.thread_id || notification.session_id) && (
                <button
                  className="cockpit-feedback-button"
                  onClick={() => void openThread(notification.thread_id ?? notification.session_id)}
                >
                  Open Thread
                </button>
              )}
              <button
                className="cockpit-feedback-button"
                onClick={() => void dismissDesktopNotification(notification.id)}
              >
                Dismiss
              </button>
            </div>
          </div>
        ))}
        {desktopNotifications.length > 1 && (
          <button className="cockpit-feedback-button" onClick={() => void dismissAllDesktopNotifications()}>
            Dismiss All Alerts
          </button>
        )}
        {queuedInsights.slice(0, 2).map((item) => (
          <div key={item.id} className="cockpit-row">
            <div className="cockpit-row-header">
              <span className="cockpit-role">{item.intervention_type}</span>
              <span className="cockpit-row-age">{formatAge(item.created_at)}</span>
            </div>
            <div className="cockpit-row-body">{item.content_excerpt}</div>
            <div className="cockpit-row-meta">
              {item.continuation_mode ? `${formatContinuityLabel(item.continuation_mode)} · ` : ""}
              {item.thread_label
                ?? (item.thread_id ? sessionTitleById[item.thread_id] ?? `thread ${item.thread_id.slice(0, 6)}` : "ambient queue")}
            </div>
            <div className="cockpit-feedback-row">
              <button
                className="cockpit-feedback-button"
                onClick={() =>
                  void queueThreadDraft(
                    item.resume_message ?? `Follow up on this deferred guardian item: ${item.content_excerpt}`,
                    item.thread_id ?? item.session_id,
                  )
                }
              >
                Draft Follow-up
              </button>
              {(item.thread_id || item.session_id) && (
                <button
                  className="cockpit-feedback-button"
                  onClick={() => void openThread(item.thread_id ?? item.session_id)}
                >
                  Open Thread
                </button>
              )}
            </div>
          </div>
        ))}
        {recentInterventions.slice(0, 2).map((item) => (
          <div key={`desktop-${item.id}`} className="cockpit-row">
            <div className="cockpit-row-header">
              <span className="cockpit-role">{item.intervention_type}</span>
              <span className="cockpit-row-age">{formatAge(item.updated_at)}</span>
            </div>
            <div className="cockpit-row-body">{item.content_excerpt}</div>
            <div className="cockpit-row-meta">
              {formatContinuityLabel(item.continuity_surface)} · {formatContinuityLabel(item.latest_outcome)}
              {item.continuation_mode ? ` · ${formatContinuityLabel(item.continuation_mode)}` : ""}
            </div>
            <div className="cockpit-feedback-row">
              <button
                className="cockpit-feedback-button"
                onClick={() =>
                  void queueThreadDraft(
                    item.resume_message ?? `Continue from this guardian intervention: ${item.content_excerpt}`,
                    item.thread_id ?? item.session_id,
                  )
                }
              >
                Continue
              </button>
              {(item.thread_id || item.session_id) && (
                <button
                  className="cockpit-feedback-button"
                  onClick={() => void openThread(item.thread_id ?? item.session_id)}
                >
                  Open Thread
                </button>
              )}
              <button
                className="cockpit-feedback-button"
                onClick={() => sendFeedback(item.id, "helpful")}
              >
                Helpful
              </button>
            </div>
          </div>
        ))}
        {presenceMetadataUnavailable && (
          <div className="cockpit-empty">Desktop continuity items unknown. Load presence continuity to confirm.</div>
        )}
        {!presenceMetadataUnavailable && desktopNotifications.length === 0 && queuedInsights.length === 0 && recentInterventions.length === 0 && (
          <div className="cockpit-empty">
            {presenceMetadataStale ? "No desktop continuity items in the last confirmed snapshot." : "No desktop continuity items yet."}
          </div>
        )}
      </div>
    </section>
  );
}
