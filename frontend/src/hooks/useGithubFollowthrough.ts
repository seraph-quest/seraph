import { useCallback, useRef, useState, type Dispatch, type SetStateAction } from "react";

import { API_URL } from "../config/constants";
import { apiFetch } from "../lib/api";
import {
  githubCapacityClosePending,
  githubCapacityCloseStored,
  githubCapacityCloseInspection,
  type GitHubCapacityCloseInspection,
} from "../lib/githubReadback";
import { publicationKey } from "../lib/repoPublication";
import type { GoalInfo, GoalLoopPayload } from "../types";
import type { ArtifactRecord } from "../components/cockpit/inspector";
import { normalizeGitHubFollowthrough } from "../components/cockpit/cockpitViewHelpers";
import {
  type CockpitFetchResult,
  type CockpitGitHubFollowthrough,
  type GitHubConnectionState,
  type OperatorAuthState,
  type PendingApproval,
} from "../components/cockpit/cockpitViewTypes";

export interface GithubFollowthroughInputs {
  operatorAuth: OperatorAuthState;
  sessionId: string | null;
  currentGoal: GoalInfo | null;
  currentGoalLoop: GoalLoopPayload | null;
  latestGuardianDossier: ArtifactRecord | null;
  pendingApprovals: PendingApproval[];
  refreshCockpit: (isCancelled?: () => boolean) => Promise<void>;
  fetchCockpitJson: (
    url: string,
    timeoutMs?: number,
    isCancelled?: () => boolean,
  ) => Promise<CockpitFetchResult>;
  setOperatorStatus: (value: string | null) => void;
}

export interface GithubFollowthrough {
  githubConnection: GitHubConnectionState | null;
  githubConnectionLoaded: boolean;
  githubFollowthrough: CockpitGitHubFollowthrough | null;
  capacityScope: string;
  capacityInspection: { scope: string; result: GitHubCapacityCloseInspection } | null;
  githubConnectionReady: boolean;
  setGithubFollowthrough: Dispatch<SetStateAction<CockpitGitHubFollowthrough | null>>;
  prepareGitHubFollowthrough: (action: "create_issue" | "create_comment") => Promise<void>;
  executeGitHubFollowthrough: () => Promise<void>;
  cancelGitHubFollowthrough: () => Promise<void>;
  closeGitHubCapacity: (acknowledged: true) => Promise<void>;
  inspectGitHubCapacity: (discardRejected?: boolean) => Promise<void>;
  reconcileGitHubFollowthrough: () => Promise<void>;
}

export function useGithubFollowthrough({
  operatorAuth,
  sessionId,
  currentGoal,
  currentGoalLoop,
  latestGuardianDossier,
  pendingApprovals,
  refreshCockpit,
  fetchCockpitJson,
  setOperatorStatus,
}: GithubFollowthroughInputs): GithubFollowthrough {

  const [githubConnection, setGithubConnection] = useState<GitHubConnectionState | null>(null);
  const [githubConnectionLoaded, setGithubConnectionLoaded] = useState(false);
  const [githubFollowthrough, setGithubFollowthrough] = useState<CockpitGitHubFollowthrough | null>(null);
  const capacityScope = `${operatorAuth.principalId}:${operatorAuth.sessionId}:${githubFollowthrough?.jobId}`;
  const capacityGeneration = useRef({ scope: capacityScope, revision: 0 });
  if (capacityGeneration.current.scope !== capacityScope) capacityGeneration.current = { scope: capacityScope, revision: capacityGeneration.current.revision + 1 };
  const [capacityInspection, setCapacityInspection] = useState<{ scope: string; result: GitHubCapacityCloseInspection } | null>(null);

  // GitHub connection metadata is intentionally loaded only when the operator
  // opens the follow-through action. It must not perturb the cockpit's stable
  // baseline refresh request set or make an external capability look ready.
  const loadGithubConnection = useCallback(async (): Promise<GitHubConnectionState | null> => {
    const result = await fetchCockpitJson(`${API_URL}/api/capabilities/github/connection`, 5000);
    setGithubConnectionLoaded(true);
    if (result.ok && result.payload && typeof result.payload === "object" && !Array.isArray(result.payload)) {
      const next = result.payload as GitHubConnectionState;
      setGithubConnection(next);
      return next;
    }
    setGithubConnection(null);
    return null;
  }, [fetchCockpitJson]);

  const githubConnectionReady = Boolean(
    githubConnection
    && githubConnection.mode === "active"
    && githubConnection.credential_configured === true
    && githubConnection.repository
    && githubConnection.revision,
  );

  async function prepareGitHubFollowthrough(action: "create_issue" | "create_comment") {
    if (!operatorAuth.principalId || !operatorAuth.sessionId || operatorAuth.status !== "authenticated") {
      setOperatorStatus("GitHub publication is blocked until the authenticated operator session is current.");
      return;
    }
    const connection = githubConnection ?? await loadGithubConnection();
    const connectionReady = Boolean(
      connection
      && connection.mode === "active"
      && connection.credential_configured === true
      && connection.repository
      && connection.revision,
    );
    if (!connectionReady || !connection?.revision) {
      setOperatorStatus("GitHub publication is blocked: configure an active repository connection and vault credential first.");
      return;
    }
    if (!currentGoal || !latestGuardianDossier?.contentSha256) {
      setOperatorStatus("GitHub publication is blocked: a verified guardian dossier for the current goal is required.");
      return;
    }
    const goalRevision = currentGoal.revision ?? currentGoalLoop?.goal.revision ?? null;
    if (!goalRevision || !sessionId) {
      setOperatorStatus("GitHub publication is blocked: the current goal/session binding is incomplete.");
      return;
    }
    const suggestedBody = [
      `Goal: ${currentGoal.title}`,
      latestGuardianDossier.summary,
    ].filter(Boolean).join("\n\n").slice(0, 19_500);
    const body = typeof window !== "undefined"
      ? window.prompt("Review the exact public GitHub text before preparing approval.", suggestedBody)
      : null;
    if (!body?.trim()) {
      setOperatorStatus("GitHub publication preparation cancelled before any network write.");
      return;
    }
    const title = action === "create_issue"
      ? (typeof window !== "undefined" ? window.prompt("Review the GitHub issue title.", currentGoal.title.slice(0, 200)) : null)
      : null;
    if (action === "create_issue" && !title?.trim()) {
      setOperatorStatus("GitHub issue preparation cancelled before any network write.");
      return;
    }
    let issueNumber: number | undefined;
    if (action === "create_comment") {
      const rawIssueNumber = typeof window !== "undefined" ? window.prompt("Enter the existing GitHub issue or PR number.") : null;
      issueNumber = rawIssueNumber ? Number.parseInt(rawIssueNumber, 10) : NaN;
      if (!Number.isSafeInteger(issueNumber) || issueNumber <= 0) {
        setOperatorStatus("GitHub comment preparation cancelled: a positive issue/PR number is required.");
        return;
      }
    }
    setOperatorStatus("Preparing the exact GitHub preview; no publication request is sent yet…");
    try {
      const response = await apiFetch(`${API_URL}/api/capabilities/github/prepare`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          conversation_id: sessionId,
          goal_id: currentGoal.id,
          goal_revision: goalRevision,
          dossier_artifact_id: latestGuardianDossier.id,
          dossier_sha256: latestGuardianDossier.contentSha256,
          connection_revision: connection.revision,
          action,
          title: action === "create_issue" ? title?.trim() : undefined,
          body: body.trim(),
          issue_number: action === "create_comment" ? issueNumber : undefined,
          idempotency_key: typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
            ? crypto.randomUUID()
            : `00000000-0000-4000-8000-${Date.now().toString(16).padStart(12, "0").slice(-12)}`,
        }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        const detail = payload && typeof payload === "object" && "detail" in payload
          ? (payload as { detail?: unknown }).detail
          : null;
        setOperatorStatus(`GitHub preview refused: ${typeof detail === "string" ? detail : "the bound dossier or connection is stale"}.`);
        return;
      }
      const next = normalizeGitHubFollowthrough(payload, true);
      if (!next) {
        setOperatorStatus("GitHub preview returned incomplete metadata; no publication action is enabled.");
        return;
      }
      if (next.approvalId && pendingApprovals.some((approval) => approval.id === next.approvalId)) {
        next.approvalStatus = "pending";
      }
      setGithubFollowthrough(next);
      setOperatorStatus("GitHub preview is ready in the approval queue. Review the exact text and approve it there.");
      await refreshCockpit();
    } catch {
      setOperatorStatus("GitHub preview could not be prepared; no publication request was sent.");
    }
  }

  async function refreshGitHubJob(jobId: string, path: "" | "/execute" | "/cancel" | "/reconcile" | "/close-capacity", body?: Record<string, unknown>, currentScope?: () => boolean) {
    if (!operatorAuth.sessionId || (currentScope && !currentScope())) return;
    const controller = new AbortController();
    const closeTimer = path === "/close-capacity" ? setTimeout(() => controller.abort(), 15000) : null;
    try {
      const response = await apiFetch(`${API_URL}/api/capabilities/github/jobs/${encodeURIComponent(jobId)}${path}`, {
        method: path ? "POST" : "GET",
        headers: path ? { "Content-Type": "application/json" } : undefined,
        body: path ? JSON.stringify(body ?? {}) : undefined,
        signal: controller.signal,
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        const detail = payload && typeof payload === "object" && "detail" in payload
          ? (payload as { detail?: unknown }).detail
          : null;
        setOperatorStatus(`GitHub follow-through refused: ${typeof detail === "string" ? detail : "the current job state is stale"}.`);
        return;
      }
      if (currentScope && !currentScope()) return;
      const next = normalizeGitHubFollowthrough(payload, githubConnectionReady);
      if (next) {
        setGithubFollowthrough((current) => ({
          ...next,
          approvalStatus: current?.approvalStatus ?? next.approvalStatus,
        }));
      }
      await refreshCockpit();
      return next;
    } catch {
      setOperatorStatus("GitHub follow-through status is temporarily unavailable; inspect the durable job before acting again.");
    } finally {
      if (closeTimer !== null) clearTimeout(closeTimer);
    }
  }

  async function executeGitHubFollowthrough() {
    const jobId = githubFollowthrough?.jobId;
    if (!jobId) return;
    setOperatorStatus("Resuming the approved GitHub publication…");
    await refreshGitHubJob(jobId, "/execute");
  }

  async function cancelGitHubFollowthrough() {
    const jobId = githubFollowthrough?.jobId;
    if (!jobId) return;
    setOperatorStatus("Cancelling GitHub publication before any further dispatch…");
    await refreshGitHubJob(jobId, "/cancel");
  }

  async function closeGitHubCapacity(acknowledged: true) {
    const jobId = githubFollowthrough?.jobId;
    const originalOwner = operatorAuth.principalId;
    const originalRoot = operatorAuth.sessionId;
    const capturedGeneration = capacityGeneration.current;
    const stillCurrent = () => capacityGeneration.current === capturedGeneration;
    if (acknowledged !== true || !jobId || !originalOwner || !originalRoot || !githubFollowthrough?.jobRevision) return;
    setCapacityInspection(null);
    try {
      const connection = await loadGithubConnection();
      const response = await apiFetch(`${API_URL}/api/auth/session`);
      const current = await response.json();
      if (!response.ok || current.principal_id !== originalOwner || current.session_id !== originalRoot || !connection || !stillCurrent()) throw new Error("Original login changed");
      const pending = githubCapacityClosePending(`${originalOwner}:${originalRoot}:${jobId}:work.github-followthrough.v1`, {
        acknowledged_capacity_close: true, expected_job_revision: githubFollowthrough.jobRevision,
        expected_connection_revision: connection.revision, expected_connection_fence: connection.active_fence,
        idempotency_key: publicationKey(), ...(githubFollowthrough.remoteId ? { remote_id: githubFollowthrough.remoteId } : {}),
      });
      const next = await refreshGitHubJob(jobId, "/close-capacity", pending.body, stillCurrent);
      if (next?.capacityClosure) pending.clear();
    } catch {
      setOperatorStatus("Capacity closure unavailable; no new request can be sent without exact original-login metadata and durable request storage.");
    }
  }

  async function inspectGitHubCapacity(discardRejected = false) {
    const jobId = githubFollowthrough?.jobId;
    const originalOwner = operatorAuth.principalId;
    const originalRoot = operatorAuth.sessionId;
    const capturedGeneration = capacityGeneration.current;
    const scope = capacityScope;
    const stillCurrent = () => capacityGeneration.current === capturedGeneration;
    if (operatorAuth.status !== "authenticated" || !jobId || !originalOwner || !originalRoot) return;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 15000);
    try {
      const pending = githubCapacityCloseStored(`${originalOwner}:${originalRoot}:${jobId}:work.github-followthrough.v1`);
      if (!pending) throw new Error("No retained close request");
      const response = await apiFetch(`${API_URL}/api/capabilities/github/jobs/${encodeURIComponent(jobId)}?pending_capacity_close=${encodeURIComponent(JSON.stringify(pending.body))}`, { signal: controller.signal });
      const payload = await response.json();
      if (!response.ok) throw new Error("Canonical pending-close inspection unavailable");
      const result = githubCapacityCloseInspection(payload.pending_capacity_close, jobId, pending.body);
      const next = normalizeGitHubFollowthrough(payload, githubConnectionReady);
      if (!next || next.jobId !== jobId || next.jobRevision !== result.job_revision) throw new Error("Canonical job inspection changed");
      if (!stillCurrent()) return;
      setGithubFollowthrough(current => ({ ...next, approvalStatus: current?.approvalStatus ?? next.approvalStatus }));
      setCapacityInspection({ scope, result });
      if (result.state === "applied") pending.clear();
      else if (discardRejected && result.state === "permanently_stale_not_applied") {
        pending.clear();
        setCapacityInspection(null);
        await loadGithubConnection();
        setOperatorStatus("Rejected request discarded. Review current metadata and acknowledge a new capacity-close request separately.");
      }
    } catch {
      if (stillCurrent()) {
        setCapacityInspection(null);
        setOperatorStatus("Pending-close inspection is inconclusive; the exact retained request is unchanged.");
      }
    } finally { clearTimeout(timer); }
  }

  async function reconcileGitHubFollowthrough() {
    const jobId = githubFollowthrough?.jobId;
    const originalOwner = operatorAuth.principalId;
    const originalRoot = operatorAuth.sessionId;
    if (!jobId || !originalOwner || !originalRoot) return;
    const suggested = githubFollowthrough.remoteId ? String(githubFollowthrough.remoteId) : "";
    const rawRemoteId = typeof window !== "undefined"
      ? window.prompt("Enter the verified GitHub object ID if it is known; leave blank to receive a durable block.", suggested)
      : null;
    const remoteId = rawRemoteId?.trim() ? Number.parseInt(rawRemoteId, 10) : undefined;
    if (remoteId !== undefined && (!Number.isSafeInteger(remoteId) || remoteId <= 0)) {
      setOperatorStatus("GitHub reconciliation cancelled: the remote ID must be a positive integer.");
      return;
    }
    if (rawRemoteId === null || !window.confirm("Authorize GET-only readback of this exact publication under the current connection revision? This does not permit another publication.")) return;
    try {
      const connection = await loadGithubConnection();
      const response = await apiFetch(`${API_URL}/api/auth/session`);
      const current = await response.json();
      if (!response.ok || current.principal_id !== originalOwner || current.session_id !== originalRoot || !connection || typeof connection.revision !== "number" || !Number.isSafeInteger(connection.revision) || connection.revision < 1) {
        setOperatorStatus("GitHub readback blocked: the original login or connection metadata changed.");
        return;
      }
      const { githubReadbackRequest } = await import("../lib/githubReadback");
      await refreshGitHubJob(jobId, "/reconcile", githubReadbackRequest(true, connection.revision, remoteId));
    } catch {
      setOperatorStatus("GitHub readback metadata unavailable; no reconciliation request was sent.");
    }
  }

  return {
    githubConnection,
    githubConnectionLoaded,
    githubFollowthrough,
    capacityScope,
    capacityInspection,
    githubConnectionReady,
    setGithubFollowthrough,
    prepareGitHubFollowthrough,
    executeGitHubFollowthrough,
    cancelGitHubFollowthrough,
    closeGitHubCapacity,
    inspectGitHubCapacity,
    reconcileGitHubFollowthrough,
  };
}
