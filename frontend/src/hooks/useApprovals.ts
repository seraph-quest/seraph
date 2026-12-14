import { useCallback, useEffect, useRef, useState, type Dispatch, type SetStateAction } from "react";

import { API_URL } from "../config/constants";
import { apiFetch } from "../lib/api";
import { appEventBus } from "../lib/appEventBus";
import { openSettingsSection } from "../lib/settingsNavigation";
import { isApprovalAuthorityReady, redactApprovalText, selectApprovalForWorkflow, type ApprovalLoadState } from "../components/cockpit/cockpitAuthority";
import { normalizePendingApprovals } from "../components/cockpit/cockpitViewHelpers";
import type { CockpitPaneId } from "../components/cockpit/layouts";
import type { WorkflowRunRecord } from "../components/cockpit/inspector";
import {
  type CockpitFetchResult,
  type CockpitGitHubFollowthrough,
  type ExactApprovalLoadState,
  type InspectorSelection,
  type OperatorAuthState,
  type PendingApproval,
} from "../components/cockpit/cockpitViewTypes";

export interface ApprovalsInputs {
  pendingApprovals: PendingApproval[];
  setPendingApprovals: Dispatch<SetStateAction<PendingApproval[]>>;
  approvalLoadState: ApprovalLoadState;
  setApprovalLoadState: Dispatch<SetStateAction<ApprovalLoadState>>;
  operatorAuth: OperatorAuthState;
  fetchCockpitJson: (
    url: string,
    timeoutMs?: number,
    isCancelled?: () => boolean,
  ) => Promise<CockpitFetchResult>;
  focusPane: (paneId: CockpitPaneId) => void;
  setSelectedInspector: Dispatch<SetStateAction<InspectorSelection | null>>;
  setPaneVisible: (paneId: CockpitPaneId, visible: boolean) => void;
  bringToFront: (paneId: CockpitPaneId) => void;
  setWindowsMenuOpen: (open: boolean) => void;
  setAdvancedWorkspaceOpen: (open: boolean) => void;
  refreshCockpit: (isCancelled?: () => boolean) => Promise<void>;
  setOperatorStatus: (value: string | null) => void;
  openThread: (sessionIdToOpen: string | null | undefined) => Promise<boolean>;
  githubFollowthrough: CockpitGitHubFollowthrough | null;
  setGithubFollowthrough: Dispatch<SetStateAction<CockpitGitHubFollowthrough | null>>;
}

export interface Approvals {
  exactApprovalLoadState: ExactApprovalLoadState;
  approvalState: Record<string, string>;
  pendingLifecycleApprovalId: string | null;
  approvalActionAllowed: (approval: PendingApproval | null | undefined) => boolean;
  approvalActionDisabled: (approval: PendingApproval | null | undefined) => boolean;
  approvalForWorkflow: (workflow: WorkflowRunRecord) => PendingApproval | null;
  openApprovalsPane: (approvalId?: string) => void;
  handleApprovalDecision: (approval: PendingApproval, decision: "approve" | "deny") => Promise<void>;
}

export function useApprovals({
  pendingApprovals,
  setPendingApprovals,
  approvalLoadState,
  setApprovalLoadState,
  operatorAuth,
  fetchCockpitJson,
  focusPane,
  setSelectedInspector,
  setPaneVisible,
  bringToFront,
  setWindowsMenuOpen,
  setAdvancedWorkspaceOpen,
  refreshCockpit,
  setOperatorStatus,
  openThread,
  githubFollowthrough,
  setGithubFollowthrough,
}: ApprovalsInputs): Approvals {

  const [exactApprovalLoadState, setExactApprovalLoadState] = useState<ExactApprovalLoadState>("idle");

  const [approvalState, setApprovalState] = useState<Record<string, string>>({});

  const exactApprovalRequestRef = useRef(0);
  const exactApprovalOwnerKeyRef = useRef<string | null>(null);

  const [pendingLifecycleApprovalId, setPendingLifecycleApprovalId] = useState<string | null>(null);

  useEffect(() => {
    if (!pendingLifecycleApprovalId) return;
    if (exactApprovalLoadState !== "ready") return;
    const approval = pendingApprovals.find((item) => item.id === pendingLifecycleApprovalId);
    if (!approval) return;
    focusPane("approvals_pane");
    setSelectedInspector({ kind: "approval", approval });
    setPendingLifecycleApprovalId(null);
    setExactApprovalLoadState("idle");
  }, [exactApprovalLoadState, focusPane, pendingApprovals, pendingLifecycleApprovalId]);

  useEffect(() => {
    if (exactApprovalOwnerKeyRef.current === null) return;
    const ownerKey = operatorAuth.principalId && operatorAuth.sessionId
      ? `${operatorAuth.principalId}:${operatorAuth.sessionId}`
      : null;
    if (exactApprovalOwnerKeyRef.current === ownerKey) return;
    exactApprovalRequestRef.current += 1;
    exactApprovalOwnerKeyRef.current = ownerKey;
    setPendingLifecycleApprovalId(null);
    setExactApprovalLoadState("idle");
  }, [operatorAuth.principalId, operatorAuth.sessionId]);

  const loadExactApproval = useCallback(async (approvalId: string, requestNumber: number, ownerKey: string) => {
    const result = await fetchCockpitJson(
      `${API_URL}/api/approvals/pending?approval_id=${encodeURIComponent(approvalId)}&limit=1`,
      5000,
    );
    if (exactApprovalRequestRef.current !== requestNumber || exactApprovalOwnerKeyRef.current !== ownerKey) return;
    if (!result.ok || !Array.isArray(result.payload)) {
      setExactApprovalLoadState("unavailable");
      return;
    }
    const matches = normalizePendingApprovals(result.payload).filter((approval) => approval.id === approvalId);
    if (matches.length !== 1) {
      setExactApprovalLoadState("missing");
      return;
    }
    const [approval] = matches;
    setPendingApprovals((current) => [
      ...current.filter((candidate) => candidate.id !== approval.id),
      approval,
    ]);
    // The exact owner-bound row is sufficient authority for this targeted
    // action even when the capped generic list was unavailable.
    setApprovalLoadState("ready");
    setExactApprovalLoadState("ready");
  }, [fetchCockpitJson]);

  const openApprovalsPane = useCallback((approvalId?: string) => {
    // The Library card carries the server-created approval id. Refresh before
    // selecting so a transient empty/stale list never looks like proof that
    // the exact approval disappeared.
    const requestNumber = exactApprovalRequestRef.current + 1;
    exactApprovalRequestRef.current = requestNumber;
    exactApprovalOwnerKeyRef.current = operatorAuth.principalId && operatorAuth.sessionId
      ? `${operatorAuth.principalId}:${operatorAuth.sessionId}`
      : null;
    setPendingLifecycleApprovalId(approvalId ?? null);
    setExactApprovalLoadState(approvalId ? "loading" : "idle");
    setApprovalLoadState("loading");
    setAdvancedWorkspaceOpen(true);
    setPaneVisible("approvals_pane", true);
    window.setTimeout(() => bringToFront("approvals_pane"), 0);
    setWindowsMenuOpen(false);
    void refreshCockpit().then(() => {
      if (approvalId && exactApprovalRequestRef.current === requestNumber && exactApprovalOwnerKeyRef.current) {
        void loadExactApproval(approvalId, requestNumber, exactApprovalOwnerKeyRef.current);
      }
    });
  }, [bringToFront, loadExactApproval, operatorAuth.principalId, operatorAuth.sessionId, refreshCockpit, setPaneVisible]);

  const approvalActionAllowed = (approval: PendingApproval | null | undefined): boolean => (
    isApprovalAuthorityReady(approval, operatorAuth, approvalLoadState)
  );
  const approvalActionDisabled = (approval: PendingApproval | null | undefined): boolean => (
    !approvalActionAllowed(approval) || approvalState[approval?.id ?? ""] === "saving"
  );

  function approvalForWorkflow(workflow: WorkflowRunRecord): PendingApproval | null {
    const attachedApprovals: PendingApproval[] = (workflow.pendingApprovals ?? []).map((attached) => ({
      id: attached.id,
      workflow_id: attached.workflowId ?? null,
      goal_id: attached.goalId ?? null,
      criterion_id: attached.criterionId ?? null,
      session_id: workflow.sessionId ?? null,
      thread_id: attached.threadId ?? workflow.threadId ?? workflow.sessionId ?? null,
      thread_label: attached.threadLabel ?? workflow.threadLabel ?? null,
      tool_name: workflow.toolName,
      risk_level: attached.riskLevel ?? workflow.riskLevel ?? "unknown",
      status: "pending",
      summary: attached.summary,
      created_at: attached.createdAt,
      resume_message: attached.resumeMessage ?? null,
      approval_conversation_id: attached.approvalConversationId ?? workflow.sessionId ?? null,
      approval_owner_principal_id: attached.approvalOwnerPrincipalId,
      approval_owner_operator_session_id: attached.approvalOwnerOperatorSessionId,
      approval_owner_source: attached.approvalOwnerSource,
      approval_owner_expires_at: attached.approvalOwnerExpiresAt,
      approval_expires_at: attached.approvalExpiresAt,
      decision_expires_at: attached.decisionExpiresAt,
      expires_at: attached.expiresAt,
      approval_scope: attached.approvalScope,
      approval_context: attached.approvalContext,
      goal_revision: attached.goalRevision,
      plan_revision: attached.planRevision,
      candidate_id: attached.candidateId,
      approval_receipt: attached.approvalReceipt,
    }));
    const selected = selectApprovalForWorkflow(pendingApprovals, {
      workflowId: workflow.runIdentity,
      goalId: workflow.goalId,
      goalRevision: workflow.goalRevision,
      criterionId: workflow.criterionId,
      planRevision: workflow.planRevision,
      candidateId: workflow.candidateId,
      sessionId: workflow.sessionId,
      conversationId: workflow.sessionId,
      ownerPrincipalId: operatorAuth.principalId,
      operatorSessionId: operatorAuth.sessionId,
      pendingApprovalIds: workflow.pendingApprovalIds,
      pendingApprovals: attachedApprovals,
    });
    return selected;
  }

  async function handleApprovalDecision(approval: PendingApproval, decision: "approve" | "deny") {
    if (approvalState[approval.id] === "saving") return;
    if (!approvalActionAllowed(approval)) {
      setApprovalState((current) => ({
        ...current,
        [approval.id]: "locked: approval owner, scope, or expiry is unavailable",
      }));
      setOperatorStatus("Approval decision locked until the backend owner, scope, and expiry are current.");
      return;
    }
    if (approval.tool_name === "connector.send" && decision === "approve") {
      // #1309: a connector send is approved only where its exact message is shown (Settings → Accounts).
      setApprovalState((current) => ({ ...current, [approval.id]: "read the exact message in Accounts first" }));
      openSettingsSection("connectors");
      return;
    }
    setApprovalState((current) => ({ ...current, [approval.id]: "saving" }));

    try {
      const response = await apiFetch(`${API_URL}/api/approvals/${approval.id}/${decision}`, {
        method: "POST",
      });
      if (!response.ok) {
        setApprovalState((current) => ({ ...current, [approval.id]: "failed" }));
        return;
      }

      const payload = await response.json();
      const nextStatus = payload?.status ?? (decision === "approve" ? "approved" : "denied");
      setApprovalState((current) => ({ ...current, [approval.id]: nextStatus }));
      if (githubFollowthrough?.approvalId === approval.id) {
        setGithubFollowthrough((current) => current ? {
          ...current,
          approvalStatus: nextStatus === "approved"
            ? "approved"
            : nextStatus === "denied"
              ? "denied"
              : nextStatus === "expired"
                ? "expired"
                : "pending",
        } : current);
      }
      setPendingApprovals((current) => current.filter((item) => item.id !== approval.id));

      if (decision === "approve" && payload?.resume_message) {
        if (payload.session_id) {
          await openThread(payload.session_id);
        }
        appEventBus.emit("approval-resume", {
          sessionId: payload.session_id ?? approval.session_id ?? null,
          message: redactApprovalText(
            payload.resume_message,
            approval.approval_scope ?? approval.approval_context,
          ),
        });
      }
    } catch {
      setApprovalState((current) => ({ ...current, [approval.id]: "failed" }));
    }
  }

  return {
    exactApprovalLoadState,
    approvalState,
    pendingLifecycleApprovalId,
    approvalActionAllowed,
    approvalActionDisabled,
    approvalForWorkflow,
    openApprovalsPane,
    handleApprovalDecision,
  };
}
