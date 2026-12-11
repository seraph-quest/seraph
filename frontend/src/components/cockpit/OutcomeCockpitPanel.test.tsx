import { fireEvent, render, screen, within } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { describe, expect, it, vi } from "vitest";
import type { ComponentProps } from "react";

import {
  OutcomeCockpitPanel,
  type OutcomeApprovalSummary,
  type OutcomeEvidenceSummary,
  type OutcomeGoalSummary,
  type OutcomeResultSummary,
  type OutcomeRouteSummary,
  type OutcomeWorkSummary,
} from "./OutcomeCockpitPanel";

const endpointFixture = {
  goal: {
    id: "goal-1",
    title: "Ship the guardian slice",
    status: "in_progress",
    revision: 4,
    progress: 42,
    success_criterion: { criterion_id: "criterion-1", description: "A backend receipt is read back", verifier_kind: "artifact_readback" },
  },
  workflow: {
    id: "run-1",
    workflow_name: "guardian-follow-up",
    status: "failed",
    summary: "The evidence step timed out",
    updated_at: "2026-09-09T10:00:00Z",
    step_records: [{ id: "evidence", status: "failed" }],
    retry_from_step_draft: "Retry the evidence step",
  },
  approval: {
    id: "approval-1",
    tool_name: "filesystem:workspace",
    summary: "Write the bounded report",
    risk_level: "high",
    status: "pending",
    created_at: "2026-09-09T09:58:00Z",
    lifecycle_boundaries: ["workspace/write"],
    permissions: { workspace_write: true },
  },
  runtime: {
    route: "openrouter",
    provider: "openrouter",
    model: "x-ai/grok-4.1-fast",
    upstream: "openrouter-primary",
    egress: "cloud_acknowledged",
  },
  evidence: {
    label: "workspace/report.md",
    summary: "Artifact receipt from the filesystem adapter",
    source: "filesystem write",
    provenance: "run-1",
    handle: "artifact-1",
  },
  outcome: {
    label: "goal_loop_outcome",
    summary: "Backend receipt says the attempt failed",
    execution: "failed",
    verification: "unknown",
    usefulness: "unknown",
    learning: "no_learning",
    receiptType: "outcome",
    candidateId: "candidate-1",
    outcomeId: "outcome-1",
    criterionId: "criterion-1",
    artifactRef: "artifact-1",
    learningRecordId: null,
  },
} as const;

function fixtureModel(overrides: {
  goal?: Partial<OutcomeGoalSummary>;
  work?: Partial<OutcomeWorkSummary>;
  approval?: Partial<OutcomeApprovalSummary>;
  route?: Partial<OutcomeRouteSummary>;
  evidence?: Partial<OutcomeEvidenceSummary>;
  result?: Partial<OutcomeResultSummary>;
} = {}) {
  const goal: OutcomeGoalSummary = {
    id: endpointFixture.goal.id,
    title: endpointFixture.goal.title,
    status: endpointFixture.goal.status,
    state: "active",
    revision: endpointFixture.goal.revision,
    progress: endpointFixture.goal.progress,
    criterionId: endpointFixture.goal.success_criterion.criterion_id,
    criterionSummary: endpointFixture.goal.success_criterion.description,
    ...overrides.goal,
  };
  const work: OutcomeWorkSummary = {
    id: endpointFixture.workflow.id,
    label: endpointFixture.workflow.workflow_name,
    status: endpointFixture.workflow.status,
    state: "failed",
    summary: endpointFixture.workflow.summary,
    updatedAt: endpointFixture.workflow.updated_at,
    stepLabel: endpointFixture.workflow.step_records[0].id,
    canInspect: true,
    canRetry: true,
    ...overrides.work,
  };
  const approval: OutcomeApprovalSummary = {
    id: endpointFixture.approval.id,
    toolLabel: endpointFixture.approval.tool_name,
    summary: endpointFixture.approval.summary,
    riskLevel: endpointFixture.approval.risk_level,
    state: "awaiting_approval",
    createdAt: endpointFixture.approval.created_at,
    scope: [...endpointFixture.approval.lifecycle_boundaries],
    permissions: Object.keys(endpointFixture.approval.permissions),
    authorized: true,
    approvalExpiry: "2099-01-01T00:00:00Z",
    boundRevision: "goal 4",
    ...overrides.approval,
  };
  const route: OutcomeRouteSummary = {
    state: "active",
    route: endpointFixture.runtime.route,
    provider: endpointFixture.runtime.provider,
    model: endpointFixture.runtime.model,
    upstream: endpointFixture.runtime.upstream,
    egress: endpointFixture.runtime.egress,
    ...overrides.route,
  };
  const evidence: OutcomeEvidenceSummary = {
    state: "active",
    ...endpointFixture.evidence,
    ...overrides.evidence,
  };
  const result: OutcomeResultSummary = {
    state: "failed",
    source: "goal loop endpoint",
    ...endpointFixture.outcome,
    ...overrides.result,
  };
  return { goal, work, approval, route, evidence, result };
}

function renderFixture(overrides: Parameters<typeof fixtureModel>[0] = {}, props: Partial<ComponentProps<typeof OutcomeCockpitPanel>> = {}) {
  return render(<OutcomeCockpitPanel {...fixtureModel(overrides)} {...props} />);
}

describe("OutcomeCockpitPanel", () => {
  it("binds endpoint-shaped goal, workflow, approval, route, evidence, and outcome fixtures", () => {
    const onApprove = vi.fn();
    const onDeny = vi.fn();
    const onInspectWork = vi.fn();
    renderFixture({}, { onApprove, onDeny, onInspectWork, onOpenPriorities: vi.fn() });

    expect(screen.getByTestId("outcome-goal-card")).toHaveAttribute("data-state", "active");
    expect(screen.getByText("Ship the guardian slice")).toBeInTheDocument();
    expect(within(screen.getByTestId("outcome-route-card")).getAllByText("openrouter").length).toBeGreaterThan(0);
    // Seraph keeps no cost ceiling (#1284), so the route card has no budget row.
    expect(screen.getByTestId("outcome-route-card")).not.toHaveTextContent(/budget|cost ceiling/);
    expect(screen.getByText("workspace/report.md")).toBeInTheDocument();
    expect(screen.getByTestId("outcome-result-card")).toHaveAttribute("data-state", "failed");
    expect(within(screen.getByTestId("outcome-approval-card")).getByText("2099-01-01T00:00:00Z")).toBeInTheDocument();
    expect(within(screen.getByTestId("outcome-approval-card")).getByText("goal 4")).toBeInTheDocument();
    expect(within(screen.getByTestId("outcome-result-card")).getByText("candidate-1")).toBeInTheDocument();
    expect(within(screen.getByTestId("outcome-result-card")).getByText("outcome-1")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    fireEvent.click(screen.getByRole("button", { name: "Deny" }));
    fireEvent.click(screen.getByRole("button", { name: "Inspect work" }));
    expect(onApprove).toHaveBeenCalledOnce();
    expect(onDeny).toHaveBeenCalledOnce();
    expect(onInspectWork).toHaveBeenCalledOnce();
  });

  it("uses the exact local host approval label and boundary disclosure", () => {
    const onApprove = vi.fn();
    renderFixture(
      { approval: { localHostExecutionRequired: true, permissions: ["local_host_execution", "workspace_write"] } },
      { onApprove },
    );

    expect(screen.getByRole("button", { name: "Approve local tests on this host" })).toBeInTheDocument();
    expect(within(screen.getByTestId("outcome-approval-card")).getByText(/filesystem, network, and host resource access/i)).toBeInTheDocument();
    expect(within(screen.getByTestId("outcome-approval-card")).getByText(/local_host_execution · workspace_write/)).toBeInTheDocument();
  });

  it("keeps stale authority visible while locking effect controls", () => {
    const onApprove = vi.fn();
    const onContinue = vi.fn();
    renderFixture(
      {
        work: { state: "stale", canContinue: true },
        approval: { state: "stale" },
        route: { state: "stale" },
      },
      { onApprove, onContinue },
    );

    expect(screen.getByTestId("outcome-approval-card")).toHaveAttribute("data-state", "stale");
    expect(screen.getByTestId("outcome-route-card")).toHaveAttribute("data-state", "stale");
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Continue run" })).toBeDisabled();
    expect(screen.getByText(/Last-known state is retained/)).toBeInTheDocument();
    expect(onApprove).not.toHaveBeenCalled();
    expect(onContinue).not.toHaveBeenCalled();
  });

  it("surfaces degraded route and unauthorized approval without guessing recovery", () => {
    renderFixture(
      {
        approval: { state: "unauthorized", authorized: false },
        route: { state: "degraded", detail: "gateway metadata unavailable" },
        evidence: {
          state: "partial_metadata",
          label: "No artifact receipt",
          summary: "Audit events are present, but the artifact is unavailable",
          source: "audit endpoint",
          handle: null,
        },
        result: {
          state: "partial_metadata",
          execution: "unknown",
          verification: "unknown",
        },
      },
      { onApprove: vi.fn(), onDeny: vi.fn() },
    );

    expect(screen.getByTestId("outcome-approval-card")).toHaveAttribute("data-state", "unauthorized");
    expect(screen.getByTestId("outcome-route-card")).toHaveAttribute("data-state", "degraded");
    expect(screen.getByText("gateway metadata unavailable")).toBeInTheDocument();
    expect(screen.getByTestId("outcome-evidence-card")).toHaveAttribute("data-state", "partial_metadata");
    expect(within(screen.getByTestId("outcome-result-card")).getByText("verification").parentElement).toHaveTextContent("unknown");
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Deny" })).toBeDisabled();
  });

  it("locks recovery effects while approval or failed work still needs inspection", () => {
    const onContinue = vi.fn();
    const onRetry = vi.fn();
    const onInspectWork = vi.fn();
    const { rerender } = renderFixture(
      { work: { state: "awaiting_approval", canContinue: true, canRetry: true } },
      { onContinue, onRetry, onInspectWork },
    );

    expect(screen.getByTestId("outcome-recovery-card")).toHaveAttribute("data-state", "awaiting_approval");
    expect(screen.getByRole("button", { name: "Continue run" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Retry backend step" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Inspect work" })).toBeInTheDocument();

    rerender(<OutcomeCockpitPanel {...fixtureModel({ work: { state: "failed", canContinue: true, canRetry: true } })} {...{ onContinue, onRetry, onInspectWork }} />);
    expect(screen.getByTestId("outcome-recovery-card")).toHaveAttribute("data-state", "failed");
    expect(screen.getByRole("button", { name: "Continue run" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Retry backend step" })).toBeDisabled();
    expect(onContinue).not.toHaveBeenCalled();
    expect(onRetry).not.toHaveBeenCalled();
  });

  it("locks every recovery effect when an active run lacks current authority", () => {
    const onContinue = vi.fn();
    const onRetry = vi.fn();
    const onBranch = vi.fn();
    renderFixture(
      {
        work: { state: "active", canContinue: true, canRetry: true, canBranch: true },
        approval: { state: "stale", authorized: false },
      },
      { onContinue, onRetry, onBranch, recoveryAuthorized: true },
    );

    expect(screen.getByRole("button", { name: "Continue run" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Retry backend step" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Branch checkpoint" })).toBeDisabled();
    expect(onContinue).not.toHaveBeenCalled();
    expect(onRetry).not.toHaveBeenCalled();
    expect(onBranch).not.toHaveBeenCalled();
  });

  it("allows an active recovery only when the parent proves authority", () => {
    const onContinue = vi.fn();
    renderFixture(
      { work: { state: "active", canContinue: true }, approval: { state: "active", authorized: true } },
      { onContinue, recoveryAuthorized: true },
    );

    const continueButton = screen.getByRole("button", { name: "Continue run" });
    expect(continueButton).toBeEnabled();
    fireEvent.click(continueButton);
    expect(onContinue).toHaveBeenCalledOnce();
  });

  it("keeps verification uncertainty and artifact lineage explicit", () => {
    renderFixture({
      evidence: {
        state: "partial_metadata",
        provenance: "source ambiguous",
        summary: "Two workflow runs could have produced this artifact",
      },
      result: {
        state: "partial_metadata",
        execution: "succeeded",
        verification: "unknown",
      },
    });

    expect(screen.getByTestId("outcome-evidence-card")).toHaveAttribute("data-state", "partial_metadata");
    expect(screen.getByText("source ambiguous")).toBeInTheDocument();
    expect(screen.getByTestId("outcome-result-card")).toHaveAttribute("data-state", "partial_metadata");
    expect(within(screen.getByTestId("outcome-result-card")).getByText("verification").parentElement).toHaveTextContent("unknown");
  });

  it("clears stale approval data into an explicit locked state", () => {
    const onApprove = vi.fn();
    render(<OutcomeCockpitPanel
      {...fixtureModel()}
      approval={null}
      approvalLoadState="stale"
      onApprove={onApprove}
    />);

    expect(screen.getByTestId("outcome-approval-card")).toHaveAttribute("data-state", "stale");
    expect(screen.getByText(/approvals endpoint is stale or unavailable/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Approve" })).not.toBeInTheDocument();
    expect(onApprove).not.toHaveBeenCalled();
  });

  it("renders redacted owner metadata alongside an awaiting decision", () => {
    renderFixture({
      approval: {
        ownerPrincipal: "…single",
        ownerSession: "…sion-1",
        ownerSource: "operator_auth_session",
        ownerExpiry: "2026-09-09T12:00:00Z",
        approvalExpiry: null,
      },
    });

    expect(screen.getByText("…single")).toBeInTheDocument();
    expect(screen.getByText("…sion-1")).toBeInTheDocument();
    expect(screen.getByText("operator_auth_session")).toBeInTheDocument();
    expect(screen.getByText("2026-09-09T12:00:00Z")).toBeInTheDocument();
  });

  it("shows the exact goal-bound GitHub preview and keeps publication approval-bound", () => {
    const onPrepare = vi.fn();
    const onExecute = vi.fn();
    const previewBody = "A reviewed decision.\n\n<!-- seraph-operation:op-1 -->";
    renderFixture({}, {
      githubConnectionReady: true,
      onPrepareGitHubFollowthrough: onPrepare,
      onExecuteGitHubFollowthrough: onExecute,
      githubFollowthrough: {
        state: "active",
        repository: "acme/example",
        action: "create_issue",
        previewTitle: "Reviewed decision",
        previewBody,
        marker: "<!-- seraph-operation:op-1 -->",
        sourceArtifactId: "dossier-1",
        approvalStatus: "approved",
        approvalExpiry: "2099-01-01T00:00:00Z",
        connectionReady: true,
      },
    });

    expect(screen.getByTestId("outcome-github-followthrough-card")).toHaveAttribute("data-state", "active");
    expect(screen.getByTestId("github-followthrough-preview")).toHaveTextContent("A reviewed decision.");
    expect(screen.getByTestId("github-followthrough-preview")).toHaveTextContent("<!-- seraph-operation:op-1 -->");
    fireEvent.click(screen.getByRole("button", { name: "Publish approved preview" }));
    expect(onExecute).toHaveBeenCalledOnce();
    expect(onPrepare).not.toHaveBeenCalled();
  });
  it("requires separate unchecked capacity acknowledgment and preserves closed unknown truth", () => {
    const close = vi.fn(); const check = vi.fn();
    const github = { state: "partial_metadata" as const, repository: "acme/example", action: "create_issue" as const,
      jobId: "job-a", jobRevision: 12, previewBody: "Exact retained text", recoveryReason: "unknown_external_effect" };
    const view = renderFixture({}, { githubFollowthrough: github, githubCapacityAcknowledgmentScope: "owner:root-a", onCloseGitHubCapacity: close, onReconcileGitHubFollowthrough: check });
    expect(screen.getByRole("button", { name: "Close GitHub capacity" })).toBeDisabled();
    fireEvent.click(screen.getByLabelText(/I authorize separate capacity closure/));
    fireEvent.click(screen.getByRole("button", { name: "Close GitHub capacity" }));
    expect(close).toHaveBeenCalledExactlyOnceWith(true); expect(check).not.toHaveBeenCalled();
    view.rerender(<OutcomeCockpitPanel {...fixtureModel()} githubFollowthrough={github} githubCapacityAcknowledgmentScope="owner:root-b" onCloseGitHubCapacity={close} />);
    expect(screen.getByLabelText(/I authorize separate capacity closure/)).not.toBeChecked();
    expect(screen.getByRole("button", { name: "Close GitHub capacity" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Close GitHub capacity" }));
    expect(close).toHaveBeenCalledTimes(1);
    view.unmount();
    renderFixture({}, { githubFollowthrough: { ...github, capacityClosure: {
      closure_id: "close-a", artifact_id: "artifact-a", artifact_sha256: "a".repeat(64),
      closed_at: "2026-10-03T00:00:00Z", native_kind: "github_followthrough_v1", observation_only: true } },
      onCloseGitHubCapacity: close, onReconcileGitHubFollowthrough: check });
    expect(screen.getByText(/Capacity released/)).toBeInTheDocument();
    expect(screen.getByText("unknown_external_effect")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Close GitHub capacity" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Check destination" })).toBeEnabled();
  });

  it.each(["inconclusive", "permanently_stale_not_applied", "applied"] as const)("separates explicit %s inspection from capacity mutation", state => {
    const close = vi.fn(), inspect = vi.fn(), discard = vi.fn();
    const github = { state: "partial_metadata" as const, repository: "acme/example", action: "create_issue" as const,
      jobId: "job-a", jobRevision: 12, previewBody: "Exact text", recoveryReason: "unknown_external_effect" };
    const closure = { closure_id: "close-a", artifact_id: "artifact-a", artifact_sha256: "a".repeat(64),
      closed_at: "2026-10-03T00:00:00Z", native_kind: "github_followthrough_v1" as const, observation_only: true as const };
    const props = { githubFollowthrough: github, githubCapacityAcknowledgmentScope: "owner:root-a",
      onCloseGitHubCapacity: close, onInspectGitHubCapacity: inspect, onDiscardRejectedGitHubCapacity: discard };
    const view = renderFixture({}, props);
    expect(inspect).not.toHaveBeenCalled(); expect(close).not.toHaveBeenCalled(); expect(discard).not.toHaveBeenCalled();
    fireEvent.click(screen.getByLabelText(/I authorize separate capacity closure/));
    fireEvent.click(screen.getByRole("button", { name: "Inspect retained close request" }));
    expect(inspect).toHaveBeenCalledOnce(); expect(close).not.toHaveBeenCalled();
    expect(screen.getByLabelText(/I authorize separate capacity closure/)).not.toBeChecked();
    const result = { state, job_id: "job-a", job_revision: 12, request: {}, request_digest: "a".repeat(64), closure: state === "applied" ? closure : null };
    view.rerender(<OutcomeCockpitPanel {...fixtureModel()} {...props} githubCapacityCloseInspection={result}
      githubFollowthrough={state === "applied" ? { ...github, capacityClosure: closure } : github} />);
    if (state === "applied") {
      expect(screen.getByText(/Capacity released/)).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Discard rejected request" })).not.toBeInTheDocument();
    } else if (state === "inconclusive") {
      expect(screen.getByText(/close outcome is inconclusive/)).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Discard rejected request" })).not.toBeInTheDocument();
    } else {
      fireEvent.click(screen.getByLabelText(/I authorize separate capacity closure/));
      fireEvent.click(screen.getByRole("button", { name: "Discard rejected request" }));
      expect(discard).toHaveBeenCalledOnce(); expect(close).not.toHaveBeenCalled();
      expect(screen.getByLabelText(/I authorize separate capacity closure/)).not.toBeChecked();
    }
  });

  it("offers Load current work when nothing is loaded for this conversation, even beside a fallback run", () => {
    const onLoadWork = vi.fn();
    const { rerender } = renderFixture({}, { onLoadWork, onInspectWork: vi.fn(), workLoadState: "partial_metadata" });

    // A workspace-wide run is shown, but this conversation's runs are not loaded yet.
    expect(screen.getByRole("button", { name: "Inspect work" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Load current work" }));
    expect(onLoadWork).toHaveBeenCalledOnce();

    // Once loaded (or stale/degraded with work shown), the load action stays hidden as before.
    rerender(<OutcomeCockpitPanel {...fixtureModel({})} onLoadWork={onLoadWork} workLoadState="stale" />);
    expect(screen.getByRole("button", { name: "Load current work" })).toBeEnabled();

    for (const workLoadState of ["active", "degraded"] as const) {
      rerender(<OutcomeCockpitPanel {...fixtureModel({})} onLoadWork={onLoadWork} workLoadState={workLoadState} />);
      expect(screen.queryByRole("button", { name: "Load current work" })).not.toBeInTheDocument();
    }
  });
});
