import { useCallback, useEffect, useRef, useState } from "react";
import {
  BadgeTone,
  ButtonVariant,
  DocumentOutputSlot,
  FrameVariant,
  RepoSourceRecoveryAction,
  TaskMethodReviewAction,
  type DocumentComparisonSnapshot,
  type RepoRepairPosture,
  type RepoRepairSnapshot,
  type RepoRepairSourcePreview,
  type ResearchDossierSnapshot,
  type SaveMethodEligibility,
  type TaskMethodSnapshot,
  type WorkBoardTaskDetail,
} from "../types";
import { makeAlnumIdempotencyKey } from "../lib/idempotency";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import { PixelBadge, PixelButton, PixelFrame } from "./primitives";

function isSha256Hex(value: unknown): value is string {
  return typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
}

function isVerifiedBwrapPosture(posture?: RepoRepairPosture | null): boolean {
  if (!posture) return false;
  const rootsValid =
    typeof posture.isolation_runtime_roots === "string"
    && posture.isolation_runtime_roots.length <= 2048
    && !posture.isolation_runtime_roots.includes("\u0000")
    && posture.isolation_runtime_roots.split(";").every((part) => !part || part.startsWith("/"));
  return Boolean(
    posture.isolation_variant === "isolated"
    && posture.isolation_claim === "bwrap_userns"
    && posture.network_isolation === "netns_loopback_only_verified"
    && posture.resource_enforcement === "rlimit_cpu_as_fsize_nproc_and_wall_timeout"
    && posture.host_access === "snapshot_bind_only"
    && !posture.isolation_unavailable_reason
    && isSha256Hex(posture.isolation_bwrap_sha256)
    && isSha256Hex(posture.isolation_probe_sha256)
    && rootsValid,
  );
}

const REASON_REQUIRED_ACTIONS = new Set<TaskMethodReviewAction>([
  TaskMethodReviewAction.Activate,
  TaskMethodReviewAction.Disable,
  TaskMethodReviewAction.Rollback,
  TaskMethodReviewAction.Delete,
]);

export interface WorkBoardTaskInspectorProps {
  bridge: SeraphHostBridge;
  taskId: string;
  onUpdated: () => Promise<void> | void;
  onClose: () => void;
}

export function WorkBoardTaskInspector({
  bridge,
  taskId,
  onUpdated,
  onClose,
}: WorkBoardTaskInspectorProps) {
  const [detail, setDetail] = useState<WorkBoardTaskDetail | null>(null);
  const [research, setResearch] = useState<ResearchDossierSnapshot | null>(null);
  const [researchReport, setResearchReport] = useState<string | null>(null);
  const [docCompare, setDocCompare] = useState<DocumentComparisonSnapshot | null>(null);
  const [docOutput, setDocOutput] = useState<{ slot: DocumentOutputSlot; text: string } | null>(null);
  const [repoRepair, setRepoRepair] = useState<RepoRepairSnapshot | null>(null);
  const [sourcePreviewData, setSourcePreviewData] = useState<RepoRepairSourcePreview | null>(null);
  const [egressConfirmed, setEgressConfirmed] = useState(false);
  const [saveMethod, setSaveMethod] = useState<SaveMethodEligibility | null>(null);
  const [methodProposal, setMethodProposal] = useState<TaskMethodSnapshot | null>(null);
  const [methodReason, setMethodReason] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const generationRef = useRef(0);
  const controllerRef = useRef<AbortController | null>(null);
  const keyCacheRef = useRef<Map<string, string>>(new Map());

  const getStableKey = (slot: string): string => {
    const existing = keyCacheRef.current.get(slot);
    if (existing) return existing;
    const created = makeAlnumIdempotencyKey(slot.replace(/[^a-zA-Z0-9]/g, "").slice(0, 10) || "wb");
    keyCacheRef.current.set(slot, created);
    return created;
  };

  const clearKey = (slot: string) => {
    keyCacheRef.current.delete(slot);
  };

  const resetTaskState = useCallback(() => {
    setDetail(null);
    setResearch(null);
    setResearchReport(null);
    setDocCompare(null);
    setDocOutput(null);
    setRepoRepair(null);
    setSourcePreviewData(null);
    setEgressConfirmed(false);
    setSaveMethod(null);
    setMethodProposal(null);
    setMethodReason("");
    setError(null);
    setNotice(null);
    setBusy(null);
    keyCacheRef.current.clear();
  }, []);

  const loadInspector = useCallback(async () => {
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    const gen = ++generationRef.current;

    setLoading(true);
    setError(null);
    try {
      const resp = await bridge.apiFetch(`/api/work-board/tasks/${encodeURIComponent(taskId)}`, {
        cache: "no-store",
        signal: controller.signal,
      });
      if (gen !== generationRef.current) return;
      if (!resp.ok) {
        setError(`Could not load task details (HTTP ${resp.status}).`);
        return;
      }
      const data = (await resp.json()) as { task?: WorkBoardTaskDetail } & WorkBoardTaskDetail;
      if (gen !== generationRef.current) return;
      const task = data.task ?? data;
      setDetail(task);

      const cap = task.capability_id ?? "";
      if (cap === "work.research-dossier.v1") {
        const resResp = await bridge.apiFetch(`/api/work-board/tasks/${encodeURIComponent(taskId)}/research`, {
          cache: "no-store",
          signal: controller.signal,
        });
        if (gen !== generationRef.current) return;
        if (resResp.ok) setResearch((await resResp.json()) as ResearchDossierSnapshot);
      }
      if (cap === "work.document-compare.v1") {
        const dcResp = await bridge.apiFetch(`/api/work-board/tasks/${encodeURIComponent(taskId)}/document-comparison`, {
          cache: "no-store",
          signal: controller.signal,
        });
        if (gen !== generationRef.current) return;
        if (dcResp.ok) setDocCompare((await dcResp.json()) as DocumentComparisonSnapshot);
      }
      const repairJobId = task.repository_review?.repository_job_id
        ?? (cap === "engineering.repo-repair.v1"
          ? task.repository_review?.job_id ?? task.attempts?.[0]?.workflow_run_id
          : undefined);
      if (repairJobId) {
        const rrResp = await bridge.apiFetch(`/api/workflows/repo-repair/${encodeURIComponent(repairJobId)}`, {
          cache: "no-store",
          signal: controller.signal,
        });
        if (gen !== generationRef.current) return;
        if (rrResp.ok) {
          const rr = (await rrResp.json()) as RepoRepairSnapshot;
          setRepoRepair({ ...rr, job_id: rr.job_id ?? repairJobId });
        }
      }
      if (cap === "agent.task.v1" && String(task.status) === "done" && !task.recovered_read_only) {
        const smResp = await bridge.apiFetch(`/api/work-board/tasks/${encodeURIComponent(taskId)}/save-method`, {
          cache: "no-store",
          signal: controller.signal,
        });
        if (gen !== generationRef.current) return;
        if (smResp.ok) {
          setSaveMethod((await smResp.json()) as SaveMethodEligibility);
        }
      }
    } catch {
      if (gen === generationRef.current && !controller.signal.aborted) {
        setError("Could not load task details due to a network error.");
      }
    } finally {
      if (gen === generationRef.current) {
        setLoading(false);
      }
    }
  }, [bridge, taskId]);

  useEffect(() => {
    resetTaskState();
    void loadInspector();
    return () => {
      generationRef.current += 1;
      controllerRef.current?.abort();
    };
  }, [taskId, resetTaskState, loadInspector]);

  const runAction = async (label: string, fn: (gen: number) => Promise<void>) => {
    const gen = generationRef.current;
    setBusy(label);
    setError(null);
    setNotice(null);
    try {
      await fn(gen);
      if (gen === generationRef.current) {
        await onUpdated();
      }
    } catch (exc) {
      if (gen === generationRef.current) {
        setError(exc instanceof Error ? exc.message : `Action '${label}' failed.`);
      }
    } finally {
      if (gen === generationRef.current) {
        setBusy(null);
      }
    }
  };

  const handleResearchControl = (action: "recover" | "cancel") =>
    runAction(`research-${action}`, async (gen) => {
      const rev = research?.task_revision ?? detail?.task_revision;
      if (typeof rev !== "number") throw new Error("Missing task revision for research action.");
      const keySlot = `res:${taskId}:${action}:${rev}`;
      const resp = await bridge.apiFetch(
        `/api/work-board/tasks/${encodeURIComponent(taskId)}/research/${action}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ expected_revision: rev, idempotency_key: getStableKey(keySlot) }),
        },
      );
      if (gen !== generationRef.current) return;
      if (!resp.ok) throw new Error(`Research ${action} failed (HTTP ${resp.status}).`);
      clearKey(keySlot);
      const body = (await resp.json()) as {
        research?: ResearchDossierSnapshot;
        cancellation?: { completed?: boolean; cancellation_pending?: boolean; reason?: string; unknown_liability_preserved?: boolean };
      };
      if (body.research) setResearch(body.research);
      if (action === "cancel" && body.cancellation) {
        if (body.cancellation.cancellation_pending || body.cancellation.completed === false) {
          setNotice(
            `Research cancellation pending${body.cancellation.reason ? `: ${body.cancellation.reason}` : ""}`
            + `${body.cancellation.unknown_liability_preserved ? " (unknown liability preserved)" : ""}.`,
          );
          return;
        }
      }
      setNotice(`Research ${action} completed.`);
    });

  const handleReadResearchReport = () =>
    runAction("research-report", async (gen) => {
      const resp = await bridge.apiFetch(
        `/api/work-board/tasks/${encodeURIComponent(taskId)}/research-report`,
        { cache: "no-store" },
      );
      if (gen !== generationRef.current) return;
      if (!resp.ok) throw new Error(`Research report unavailable (HTTP ${resp.status}).`);
      setResearchReport(await resp.text());
    });

  const handleDocControl = (action: "recover" | "retry" | "reconcile") =>
    runAction(`doc-${action}`, async (gen) => {
      const rev = docCompare?.task_revision ?? detail?.task_revision;
      if (typeof rev !== "number") throw new Error("Missing task revision for document comparison action.");
      const keySlot = `doc:${taskId}:${action}:${rev}`;
      const resp = await bridge.apiFetch(
        `/api/work-board/tasks/${encodeURIComponent(taskId)}/document-comparison/${action}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ expected_revision: rev, idempotency_key: getStableKey(keySlot) }),
        },
      );
      if (gen !== generationRef.current) return;
      if (!resp.ok) throw new Error(`Document comparison ${action} failed (HTTP ${resp.status}).`);
      clearKey(keySlot);
      setNotice(`Document comparison ${action} completed.`);
      await loadInspector();
    });

  const handleReadDocOutput = (slot: DocumentOutputSlot) =>
    runAction(`doc-out-${slot}`, async (gen) => {
      const resp = await bridge.apiFetch(
        `/api/work-board/tasks/${encodeURIComponent(taskId)}/document-output/${slot}`,
        { cache: "no-store" },
      );
      if (gen !== generationRef.current) return;
      if (!resp.ok) throw new Error(`Output '${slot}' unavailable (HTTP ${resp.status}).`);
      const data = (await resp.json()) as { text?: string };
      setDocOutput({ slot, text: data.text ?? "" });
    });

  const resolveRepairJobId = (): string | undefined =>
    repoRepair?.job_id
    ?? detail?.repository_review?.repository_job_id
    ?? detail?.repository_review?.job_id;

  const handlePreviewSource = () =>
    runAction("source-preview", async (gen) => {
      const jobId = resolveRepairJobId();
      if (!jobId) throw new Error("No repository repair job id available.");
      const resp = await bridge.apiFetch(
        `/api/workflows/repo-repair/${encodeURIComponent(jobId)}/source-preview`,
        { cache: "no-store" },
      );
      if (gen !== generationRef.current) return;
      if (!resp.ok) throw new Error(`Source preview unavailable (HTTP ${resp.status}).`);
      const preview = (await resp.json()) as RepoRepairSourcePreview;
      setSourcePreviewData(preview);
      setEgressConfirmed(false);
    });

  const handleCodeEgressConsent = () =>
    runAction("code-egress-consent", async (gen) => {
      const jobId = resolveRepairJobId();
      const jobRev = sourcePreviewData?.revision ?? repoRepair?.revision;
      if (!jobId || typeof jobRev !== "number") {
        throw new Error("Refresh repair details and load source preview before approving egress.");
      }
      if (!sourcePreviewData) {
        throw new Error("Preview the source packet before authorizing code egress.");
      }
      if (!egressConfirmed) {
        throw new Error("Check the confirmation box before authorizing code egress.");
      }
      const pkt = sourcePreviewData.source_packet;
      const eg = sourcePreviewData.egress;
      const review = sourcePreviewData.repository_review;
      if (!pkt?.artifact_sha256 || !pkt?.source_manifest_sha256 || !eg?.effective_profile_id) {
        throw new Error("Source preview is missing required packet digests or profile.");
      }
      const isIteration = Boolean(
        review?.iteration_id
        && typeof review?.iteration_index === "number"
        && review?.preparation_digest
        && eg.request_body_digest
        && eg.request_route_digest
        && eg.egress_envelope_digest
        && eg.diagnostics_digest
        && eg.redaction_version,
      );
      const keySlot = `rre:${jobId}:${jobRev}:${pkt.artifact_sha256.slice(0, 12)}`;
      const payload: Record<string, unknown> = {
        expected_job_revision: jobRev,
        source_packet_digest: pkt.artifact_sha256,
        expected_source_manifest_digest: pkt.source_manifest_sha256,
        expected_profile_id: eg.effective_profile_id,
        acknowledged_selected_source: true,
        idempotency_key: getStableKey(keySlot),
      };
      if (isIteration && review) {
        payload.expected_iteration_index = review.iteration_index;
        payload.expected_iteration_id = review.iteration_id;
        payload.expected_preparation_digest = review.preparation_digest;
        payload.expected_request_body_digest = eg.request_body_digest;
        payload.expected_request_route_digest = eg.request_route_digest;
        payload.expected_egress_envelope_digest = eg.egress_envelope_digest;
        payload.expected_diagnostics_digest = eg.diagnostics_digest;
        payload.expected_redaction_version = eg.redaction_version;
        payload.acknowledged_diagnostics = true;
      } else {
        if (!eg.effective_model_id) {
          throw new Error("Legacy source preview is missing expected_model_id.");
        }
        payload.expected_model_id = eg.effective_model_id;
      }
      const resp = await bridge.apiFetch(
        `/api/workflows/repo-repair/${encodeURIComponent(jobId)}/code-egress-consent`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        },
      );
      if (gen !== generationRef.current) return;
      if (!resp.ok) throw new Error(`Code egress consent failed (HTTP ${resp.status}).`);
      clearKey(keySlot);
      setNotice("Code egress consent recorded.");
      setEgressConfirmed(false);
      await loadInspector();
    });

  const handleResumeRepair = () =>
    runAction("repo-resume", async (gen) => {
      const jobId = resolveRepairJobId();
      const proposal = repoRepair?.patch_proposal ?? repoRepair?.proposal;
      const approvalId = repoRepair?.approval?.id ?? repoRepair?.approval?.approval_id ?? proposal?.approval_id;
      const jobRev = repoRepair?.revision;
      const proposalRev = proposal?.revision;
      if (!jobId || !approvalId || !proposal?.proposal_id || typeof jobRev !== "number" || typeof proposalRev !== "number") {
        throw new Error("Missing approved proposal or revision metadata to resume repair.");
      }
      const keySlot = `rrs:${jobId}:${jobRev}:${proposal.proposal_id}`;
      const resp = await bridge.apiFetch(
        `/api/workflows/repo-repair/${encodeURIComponent(jobId)}/resume`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            approval_id: approvalId,
            proposal_id: proposal.proposal_id,
            expected_proposal_revision: proposalRev,
            expected_job_revision: jobRev,
            idempotency_key: getStableKey(keySlot),
          }),
        },
      );
      if (gen !== generationRef.current) return;
      if (!resp.ok) throw new Error(`Repair resume failed (HTTP ${resp.status}).`);
      clearKey(keySlot);
      setNotice("Repository repair resumed.");
      await loadInspector();
    });

  const handleSourceRecovery = (action: RepoSourceRecoveryAction) =>
    runAction("repo-recovery", async (gen) => {
      const jobRev = repoRepair?.revision;
      const taskRev = detail?.task_revision;
      const hasValidTaskRev = typeof taskRev === "number" && Number.isInteger(taskRev) && taskRev >= 1;
      const hasValidJobRev = typeof jobRev === "number" && Number.isInteger(jobRev) && jobRev >= 0;
      let resp: Response;
      if (taskId && hasValidTaskRev) {
        const body: {
          expected_task_revision: number;
          expected_job_revision?: number;
          action: RepoSourceRecoveryAction;
        } = {
          expected_task_revision: taskRev,
          action,
        };
        if (hasValidJobRev) {
          body.expected_job_revision = jobRev;
        }
        resp = await bridge.apiFetch(
          `/api/work-board/tasks/${encodeURIComponent(taskId)}/source-recovery`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
          },
        );
      } else {
        const jobId = resolveRepairJobId();
        if (!jobId || !hasValidJobRev) {
          throw new Error("Missing repository repair revision for source recovery.");
        }
        resp = await bridge.apiFetch(
          `/api/workflows/repo-repair/${encodeURIComponent(jobId)}/source-recovery`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              expected_job_revision: jobRev,
              action,
            }),
          },
        );
      }
      if (gen !== generationRef.current) return;
      if (!resp.ok) {
        const payload = (await resp.json().catch(() => null)) as { detail?: { code?: unknown } | string } | null;
        const detailCode = typeof payload?.detail === "object" && payload?.detail !== null
          && typeof payload.detail.code === "string"
          ? payload.detail.code
          : null;
        throw new Error(
          detailCode
            ? `Source recovery failed (HTTP ${resp.status}: ${detailCode}).`
            : `Source recovery failed (HTTP ${resp.status}).`,
        );
      }
      setNotice(`Source recovery (${action}) submitted.`);
      await loadInspector();
    });

  const loadMethodProposal = async (proposalId: string, gen: number) => {
    const resp = await bridge.apiFetch(`/api/memory/task-methods/${encodeURIComponent(proposalId)}`, {
      cache: "no-store",
    });
    if (gen !== generationRef.current) return;
    if (!resp.ok) {
      throw new Error(`Could not refresh saved method proposal (HTTP ${resp.status}).`);
    }
    setMethodProposal((await resp.json()) as TaskMethodSnapshot);
  };

  const handleSaveMethod = () =>
    runAction("save-method", async (gen) => {
      if (!saveMethod?.eligible || !saveMethod.source_attempt) {
        throw new Error("Task is not currently eligible to save as a reusable method.");
      }
      const keySlot = `meth:${taskId}:${saveMethod.expected_revision}:${saveMethod.source_attempt}`;
      const resp = await bridge.apiFetch(
        `/api/work-board/tasks/${encodeURIComponent(taskId)}/save-method`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            expected_revision: saveMethod.expected_revision,
            source_attempt: saveMethod.source_attempt,
            parameter_selections: [],
            idempotency_key: getStableKey(keySlot),
          }),
        },
      );
      if (gen !== generationRef.current) return;
      if (!resp.ok) throw new Error(`Save method failed (HTTP ${resp.status}).`);
      clearKey(keySlot);
      const saved = (await resp.json()) as { proposal_id?: string };
      if (saved.proposal_id) {
        await loadMethodProposal(saved.proposal_id, gen);
      }
      setNotice("Reusable procedure candidate saved.");
    });

  const handleTaskMethodAction = (action: TaskMethodReviewAction) =>
    runAction(`method-${action}`, async (gen) => {
      if (!methodProposal?.proposal_id || !methodProposal.artifact_digest || !methodProposal.scope_digest) {
        throw new Error("Method digest metadata is missing; refresh the proposal first.");
      }
      if (REASON_REQUIRED_ACTIONS.has(action) && !methodReason.trim()) {
        throw new Error(`Provide a brief reason before calling '${action}'.`);
      }
      const keySlot = `mrev:${methodProposal.proposal_id}:${methodProposal.expected_revision}:${action}`;
      const resp = await bridge.apiFetch("/api/memory/task-methods/actions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          proposal_id: methodProposal.proposal_id,
          expected_revision: methodProposal.expected_revision,
          artifact_digest: methodProposal.artifact_digest,
          scope_digest: methodProposal.scope_digest,
          action,
          reason: methodReason.trim(),
          idempotency_key: getStableKey(keySlot),
        }),
      });
      if (gen !== generationRef.current) return;
      if (!resp.ok) throw new Error(`Method '${action}' failed (HTTP ${resp.status}).`);
      clearKey(keySlot);
      await loadMethodProposal(methodProposal.proposal_id, gen);
      setMethodReason("");
      setNotice(`Procedure action '${action}' applied.`);
    });

  const posture = repoRepair?.executor_posture;
  const isBwrapIsolated = isVerifiedBwrapPosture(posture);
  const repairProposal = repoRepair?.patch_proposal ?? repoRepair?.proposal;
  const repairApprovalId = repoRepair?.approval?.id ?? repoRepair?.approval?.approval_id ?? repairProposal?.approval_id;
  const previewModel = sourcePreviewData?.egress?.effective_model_id ?? sourcePreviewData?.egress?.request_body?.model;

  return (
    <PixelFrame variant={FrameVariant.Recessed} className="px-card" data-testid="workboard-task-inspector">
      <div className="px-row-between">
        <h3 className="px-title">{detail ? `Inspect: ${detail.title}` : "Task Inspector"}</h3>
        <div className="px-row-gap">
          <PixelButton variant={ButtonVariant.Ghost} onClick={() => void loadInspector()} disabled={loading || busy !== null}>
            <span>Refresh</span>
          </PixelButton>
          <PixelButton variant={ButtonVariant.Ghost} onClick={onClose}>
            <span>Close</span>
          </PixelButton>
        </div>
      </div>
      {error ? <div className="px-muted" role="alert">{error}</div> : null}
      {notice ? <div className="px-muted" role="status">{notice}</div> : null}
      {loading && !detail ? (
        <div className="px-muted">Loading task details...</div>
      ) : detail ? (
        <div style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
          <div className="px-row-gap" style={{ flexWrap: "wrap" }}>
            <PixelBadge tone={BadgeTone.Off}>{String(detail.status)}</PixelBadge>
            <PixelBadge tone={BadgeTone.Off}>rev {detail.task_revision}</PixelBadge>
            {detail.capability_id ? <PixelBadge tone={BadgeTone.Ready}>{detail.capability_id}</PixelBadge> : null}
          </div>

          {research ? (
            <div className="px-editor-card" data-testid="inspector-research-panel">
              <div className="px-row-between">
                <strong>Research Dossier</strong>
                <PixelBadge tone={research.no_learning ? BadgeTone.Ready : BadgeTone.Off}>
                  {research.phase ?? research.status}
                </PixelBadge>
              </div>
              <div className="px-row-gap" style={{ flexWrap: "wrap" }}>
                {research.report_available ? (
                  <PixelButton variant={ButtonVariant.Primary} disabled={busy !== null} onClick={() => void handleReadResearchReport()}>
                    <span>Read Report</span>
                  </PixelButton>
                ) : null}
                {research.recoverable ? (
                  <PixelButton variant={ButtonVariant.Secondary} disabled={busy !== null} onClick={() => void handleResearchControl("recover")}>
                    <span>Recover</span>
                  </PixelButton>
                ) : null}
                {research.cancel_available ? (
                  <PixelButton variant={ButtonVariant.Danger} disabled={busy !== null} onClick={() => void handleResearchControl("cancel")}>
                    <span>Cancel Research</span>
                  </PixelButton>
                ) : null}
              </div>
              {researchReport !== null ? (
                <pre className="px-muted" style={{ whiteSpace: "pre-wrap", maxHeight: "220px", overflowY: "auto" }}>
                  {researchReport}
                </pre>
              ) : null}
            </div>
          ) : null}

          {docCompare ? (
            <div className="px-editor-card" data-testid="inspector-doc-compare-panel">
              <div className="px-row-between">
                <strong>Document Comparison</strong>
                <PixelBadge tone={BadgeTone.Off}>{docCompare.reason_code ?? docCompare.status}</PixelBadge>
              </div>
              <div className="px-row-gap" style={{ flexWrap: "wrap" }}>
                {docCompare.report_available ? (
                  <>
                    <PixelButton variant={ButtonVariant.Primary} disabled={busy !== null} onClick={() => void handleReadDocOutput(DocumentOutputSlot.Report)}>
                      <span>Read Report</span>
                    </PixelButton>
                    <PixelButton variant={ButtonVariant.Secondary} disabled={busy !== null} onClick={() => void handleReadDocOutput(DocumentOutputSlot.Csv)}>
                      <span>Read CSV</span>
                    </PixelButton>
                    <PixelButton variant={ButtonVariant.Ghost} disabled={busy !== null} onClick={() => void handleReadDocOutput(DocumentOutputSlot.Manifest)}>
                      <span>Read Manifest</span>
                    </PixelButton>
                  </>
                ) : null}
                {docCompare.recoverable ? (
                  <PixelButton variant={ButtonVariant.Secondary} disabled={busy !== null} onClick={() => void handleDocControl("recover")}>
                    <span>Recover</span>
                  </PixelButton>
                ) : null}
                {docCompare.retryable ? (
                  <PixelButton variant={ButtonVariant.Secondary} disabled={busy !== null} onClick={() => void handleDocControl("retry")}>
                    <span>Retry</span>
                  </PixelButton>
                ) : null}
                {!docCompare.cleanup_proven || !docCompare.quiescence_recorded ? (
                  <PixelButton variant={ButtonVariant.Ghost} disabled={busy !== null} onClick={() => void handleDocControl("reconcile")}>
                    <span>Reconcile</span>
                  </PixelButton>
                ) : null}
              </div>
              {docOutput ? (
                <pre className="px-muted" style={{ whiteSpace: "pre-wrap", maxHeight: "220px", overflowY: "auto" }}>
                  {docOutput.text}
                </pre>
              ) : null}
            </div>
          ) : null}

          {repoRepair ? (
            <div className="px-editor-card" data-testid="inspector-repo-repair-panel">
              <div className="px-row-between">
                <strong>Repository Repair</strong>
                <div className="px-row-gap">
                  <PixelBadge tone={isBwrapIsolated ? BadgeTone.Ready : BadgeTone.NeedsYou}>
                    {isBwrapIsolated ? "bwrap_userns" : posture?.isolation_claim ?? "not_isolated"}
                  </PixelBadge>
                  <PixelBadge tone={BadgeTone.Off}>{repoRepair.status ?? "unknown"}</PixelBadge>
                </div>
              </div>
              {posture?.isolation_unavailable_reason ? (
                <div className="px-muted">Isolation unavailable: {posture.isolation_unavailable_reason}</div>
              ) : null}
              <div className="px-row-gap" style={{ flexWrap: "wrap" }}>
                <PixelButton variant={ButtonVariant.Ghost} disabled={busy !== null} onClick={() => void handlePreviewSource()}>
                  <span>Preview Source</span>
                </PixelButton>
                {repairApprovalId && repairProposal?.proposal_id ? (
                  <PixelButton variant={ButtonVariant.Primary} disabled={busy !== null} onClick={() => void handleResumeRepair()}>
                    <span>Resume Patch</span>
                  </PixelButton>
                ) : null}
                {repoRepair.source_recovery ? (
                  <PixelButton
                    variant={ButtonVariant.Secondary}
                    disabled={busy !== null}
                    onClick={() => void handleSourceRecovery(RepoSourceRecoveryAction.ReconcileOriginalCleanup)}
                  >
                    <span>Reconcile Cleanup</span>
                  </PixelButton>
                ) : null}
              </div>
              {sourcePreviewData ? (
                <div style={{ display: "flex", flexDirection: "column", gap: "6px" }}>
                  <div className="px-muted">
                    Route: {sourcePreviewData.egress?.effective_profile_id ?? "unknown"}
                    {previewModel ? ` · Model: ${previewModel}` : ""}
                    {sourcePreviewData.egress?.effective_upstream ? ` · Upstream: ${sourcePreviewData.egress.effective_upstream}` : ""}
                  </div>
                  {sourcePreviewData.egress?.provider_plaintext_disclosure ? (
                    <div className="px-muted">{sourcePreviewData.egress.provider_plaintext_disclosure}</div>
                  ) : null}
                  {sourcePreviewData.egress?.redaction_version ? (
                    <div className="px-muted">Redaction version: {sourcePreviewData.egress.redaction_version}</div>
                  ) : null}
                  {sourcePreviewData.egress?.diagnostics !== undefined ? (
                    <pre className="px-muted" data-testid="repo-repair-diagnostics" style={{ whiteSpace: "pre-wrap", maxHeight: "160px", overflowY: "auto" }}>
                      {typeof sourcePreviewData.egress.diagnostics === "string"
                        ? sourcePreviewData.egress.diagnostics
                        : JSON.stringify(sourcePreviewData.egress.diagnostics, null, 2)}
                    </pre>
                  ) : null}
                  {sourcePreviewData.source_packet?.selected_files?.length ? (
                    <pre className="px-muted" style={{ whiteSpace: "pre-wrap", maxHeight: "180px", overflowY: "auto" }}>
                      {sourcePreviewData.source_packet.selected_files.map((f) => `${f.path ?? "file"} (${f.size_bytes ?? 0} B)`).join("\n")}
                    </pre>
                  ) : null}
                  <label className="px-row-gap" style={{ fontSize: "12px" }}>
                    <input
                      type="checkbox"
                      aria-label="Confirm code egress consent"
                      checked={egressConfirmed}
                      onChange={(e) => setEgressConfirmed(e.target.checked)}
                    />
                    <span>Authorize sending the previewed source packet to the configured model.</span>
                  </label>
                  <PixelButton
                    variant={ButtonVariant.Primary}
                    disabled={busy !== null || !egressConfirmed}
                    onClick={() => void handleCodeEgressConsent()}
                  >
                    <span>Approve Code Egress</span>
                  </PixelButton>
                </div>
              ) : null}
            </div>
          ) : null}

          {saveMethod ? (
            <div className="px-editor-card" data-testid="inspector-save-method-panel">
              <div className="px-row-between">
                <strong>Reusable Procedure</strong>
                <PixelBadge tone={saveMethod.eligible ? BadgeTone.Ready : BadgeTone.Off}>
                  {saveMethod.eligible ? "eligible" : "not eligible"}
                </PixelBadge>
              </div>
              {saveMethod.eligible ? (
                <div className="px-row-gap" style={{ flexWrap: "wrap" }}>
                  <PixelButton variant={ButtonVariant.Primary} disabled={busy !== null} onClick={() => void handleSaveMethod()}>
                    <span>Save as Method</span>
                  </PixelButton>
                </div>
              ) : (
                <div className="px-muted">{saveMethod.reason_code ?? "procedure_source_not_completed"}</div>
              )}
              {methodProposal ? (
                <div style={{ display: "flex", flexDirection: "column", gap: "6px" }}>
                  <div className="px-row-gap" style={{ flexWrap: "wrap" }}>
                    <PixelBadge tone={BadgeTone.Off}>{methodProposal.status}</PixelBadge>
                    <PixelBadge tone={BadgeTone.Off}>rev {methodProposal.expected_revision}</PixelBadge>
                  </div>
                  <input
                    className="px-input"
                    aria-label="Procedure Review Reason"
                    placeholder="Reason (required for activate, disable, rollback, delete)"
                    value={methodReason}
                    onChange={(e) => setMethodReason(e.target.value)}
                  />
                  <div className="px-row-gap" style={{ flexWrap: "wrap" }}>
                    {methodProposal.status === "proposed" ? (
                      <>
                        <PixelButton variant={ButtonVariant.Primary} disabled={busy !== null} onClick={() => void handleTaskMethodAction(TaskMethodReviewAction.Accept)}>
                          <span>Accept</span>
                        </PixelButton>
                        <PixelButton variant={ButtonVariant.Danger} disabled={busy !== null} onClick={() => void handleTaskMethodAction(TaskMethodReviewAction.Reject)}>
                          <span>Reject</span>
                        </PixelButton>
                      </>
                    ) : null}
                    {methodProposal.status === "accepted" && methodProposal.configured_baseline ? (
                      <PixelButton variant={ButtonVariant.Secondary} disabled={busy !== null} onClick={() => void handleTaskMethodAction(TaskMethodReviewAction.Activate)}>
                        <span>Activate</span>
                      </PixelButton>
                    ) : null}
                    {methodProposal.status === "accepted" && !methodProposal.configured_baseline ? (
                      <PixelButton variant={ButtonVariant.Ghost} disabled={busy !== null} onClick={() => void handleTaskMethodAction(TaskMethodReviewAction.Disable)}>
                        <span>Disable</span>
                      </PixelButton>
                    ) : null}
                  </div>
                </div>
              ) : null}
            </div>
          ) : null}
        </div>
      ) : null}
    </PixelFrame>
  );
}
