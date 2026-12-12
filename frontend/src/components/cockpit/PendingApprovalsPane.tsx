// Pending approvals pane of the cockpit (#1516): split out of CockpitView. The
// workspace window frame and the owner-bound list state stay with CockpitView;
// behaviour and DOM are unchanged.
import { approvalActionLabel, formatAge, isLocalHostExecutionApproval } from "./cockpitViewShared";
import { redactApprovalText, type ApprovalLoadState } from "./cockpitAuthority";
import type { ExactApprovalLoadState, PendingApproval } from "./cockpitViewTypes";

export interface PendingApprovalsPaneProps {
  approvals: PendingApproval[];
  loadState: ApprovalLoadState;
  pendingLifecycleApprovalId: string | null;
  exactApprovalLoadState: ExactApprovalLoadState;
  selectedApprovalId: string | null;
  approvalStateById: Record<string, string>;
  onSelectApproval: (approval: PendingApproval) => void;
  onQueueThreadDraft: (message: string, sessionIdToOpen?: string | null) => Promise<void>;
  onOpenThread: (sessionIdToOpen: string | null | undefined) => Promise<boolean>;
  approvalActionDisabled: (approval: PendingApproval | null | undefined) => boolean;
  onApprovalDecision: (approval: PendingApproval, decision: "approve" | "deny") => Promise<void>;
}

export function PendingApprovalsPane({
  approvals,
  loadState,
  pendingLifecycleApprovalId,
  exactApprovalLoadState,
  selectedApprovalId,
  approvalStateById,
  onSelectApproval,
  onQueueThreadDraft,
  onOpenThread,
  approvalActionDisabled,
  onApprovalDecision,
}: PendingApprovalsPaneProps) {
  return (
    <>
      {loadState === "loading" && (
        <div className="cockpit-sublist-item" role="status" aria-live="polite">
          Refreshing the authoritative approval list…
        </div>
      )}
      {loadState === "stale" && (
        <div className="cockpit-sublist-item" role="alert">
          The approval list could not be refreshed. Existing approval actions remain unavailable until the owner-bound list is read successfully.
        </div>
      )}
      {pendingLifecycleApprovalId && exactApprovalLoadState === "loading" && (
        <div className="cockpit-sublist-item" role="status" aria-live="polite">
          Reading the exact server-owned approval before selecting it…
        </div>
      )}
      {pendingLifecycleApprovalId && exactApprovalLoadState === "unavailable" && (
        <div className="cockpit-sublist-item" role="alert">
          The exact approval <span className="font-mono">{pendingLifecycleApprovalId}</span> could not be read for this owner session. No other approval was selected; retry from the procedure card.
        </div>
      )}
      {pendingLifecycleApprovalId && exactApprovalLoadState === "missing" && (
        <div className="cockpit-sublist-item" role="status" aria-live="polite">
          Exact approval <span className="font-mono">{pendingLifecycleApprovalId}</span> is unavailable for this owner session. No other pending approval was selected; refresh the procedure card to reconcile its server-owned receipt.
        </div>
      )}
      <div className="cockpit-list">
        {approvals.map((approval) => (
          <div key={approval.id} className="cockpit-row">
          <button
            className={`cockpit-row-button ${
              selectedApprovalId === approval.id ? "active" : ""
            }`}
            onClick={() => onSelectApproval(approval)}
          >
            <div className="cockpit-row-header">
              <span className="cockpit-role">{approval.tool_name}</span>
              <span className="cockpit-row-age">{formatAge(approval.created_at)}</span>
            </div>
            <div className="cockpit-row-body">{redactApprovalText(approval.summary, approval.approval_scope ?? approval.approval_context)}</div>
            <div className="cockpit-row-meta">
              {approval.risk_level} risk
              {approval.thread_label
                ? ` · ${approval.thread_label}`
                : approval.thread_id
                  ? ` · thread ${approval.thread_id.slice(0, 6)}`
                  : ""}
            </div>
            {isLocalHostExecutionApproval(approval) && (
              <div className="cockpit-row-meta text-amber-200">Host permission · no isolation guarantee · review the exact host scope</div>
            )}
          </button>
          <div className="cockpit-feedback-row">
            {approval.resume_message && (
              <button
                className="cockpit-feedback-button"
                onClick={() =>
                  void onQueueThreadDraft(
                    redactApprovalText(
                      approval.resume_message,
                      approval.approval_scope ?? approval.approval_context,
                    ),
                    approval.thread_id ?? approval.session_id,
                  )
                }
              >
                Continue
              </button>
            )}
            {(approval.thread_id || approval.session_id) && (
              <button
                className="cockpit-feedback-button"
                onClick={() => void onOpenThread(approval.thread_id ?? approval.session_id)}
              >
                Open Thread
              </button>
            )}
            <button
              className="cockpit-feedback-button"
              disabled={approvalActionDisabled(approval)}
              onClick={() => void onApprovalDecision(approval, "approve")}
            >
              {approvalActionLabel(approval)}
            </button>
            <button
              className="cockpit-feedback-button"
              disabled={approvalActionDisabled(approval)}
              onClick={() => void onApprovalDecision(approval, "deny")}
            >
              Deny
            </button>
            <span className="cockpit-feedback-status">
              {approvalStateById[approval.id] ?? "pending"}
            </span>
          </div>
          </div>
        ))}
        {approvals.length === 0 && loadState === "ready" && !pendingLifecycleApprovalId && (
          <div className="cockpit-empty">No pending approvals.</div>
        )}
      </div>
    </>
  );
}