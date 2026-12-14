import { type Dispatch, type SetStateAction, useEffect, useRef, useState } from "react";
import type { CockpitData } from "../../../hooks/useCockpitData";
import type { WorkflowRuns } from "../../../hooks/useWorkflowRuns";
import type { GuardianInboxEvidencePreview, GuardianInboxEvidenceRef } from "../../../types";
import type { WorkBoardArtifactInspectRequest } from "../WorkBoardPanel";
import { type BoardArtifactRecord, boardBoundJobMatchesReference } from "../boardBoundResults";
import type { InspectorSelection } from "../cockpitViewTypes";
import { type ArtifactRecord, resolveWorkBoardArtifact } from "../inspector";
import type { CockpitPaneId } from "../layouts";
import {
  type PartialArtifactInspectionBinding,
  type PartialArtifactInspectionReceipt,
  type PartialArtifactInspectionRequest,
  partialInspectionKey,
  partialJobHasExactReceipt,
} from "../partialArtifactInspection";

/** Refs shared by the work-board inspections, and their unmount cleanup. Moved verbatim from CockpitView (#1529). */
export function useWorkBoardInspectionRefs({ cockpitData }: { cockpitData: CockpitData }) {
  const workBoardInspectionGenerationRef = useRef(0);
  const partialReceiptElement = useRef<HTMLDivElement | null>(null);
  const partialPresentation = useRef<{ binding: PartialArtifactInspectionBinding; current: () => boolean; resolve: (value: PartialArtifactInspectionReceipt | null) => void } | null>(null);
  const currentPartialOwner = useRef(cockpitData.operatorAuth);
  currentPartialOwner.current = cockpitData.operatorAuth;
  useEffect(() => () => {
    workBoardInspectionGenerationRef.current += 1;
    partialPresentation.current?.resolve(null); partialPresentation.current = null;
  }, []);
  return { workBoardInspectionGenerationRef, partialReceiptElement, partialPresentation, currentPartialOwner };
}

export type WorkBoardInspectionRefs = ReturnType<typeof useWorkBoardInspectionRefs>;

export interface WorkBoardInspectionInputs {
  refs: WorkBoardInspectionRefs;
  cockpitData: CockpitData;
  wfRuns: WorkflowRuns;
  artifacts: ArtifactRecord[];
  selectedInspector: InspectorSelection | null;
  setSelectedInspector: Dispatch<SetStateAction<InspectorSelection | null>>;
  visibleSections: { inspector: boolean };
  focusPane: (paneId: CockpitPaneId) => void;
  setOperatorStatus: (value: string | null) => void;
}

/**
 * Opens work-board, partial-receipt and Guardian inbox evidence in the inspector. Holds the
 * partial-receipt presentation effect at its original place in the effect order. Moved verbatim from CockpitView (#1529).
 */
export function useWorkBoardInspection({
  refs: { workBoardInspectionGenerationRef, partialReceiptElement, partialPresentation, currentPartialOwner },
  cockpitData, wfRuns, artifacts, selectedInspector, setSelectedInspector, visibleSections, focusPane, setOperatorStatus,
}: WorkBoardInspectionInputs) {
  const [workBoardEvidenceStatus, setWorkBoardEvidenceStatus] = useState<string | null>(null);

  function inspectWorkBoardWorkflowRun(workflowRunId: string, ownerSessionId: string | null) {
    const inspectionGeneration = ++workBoardInspectionGenerationRef.current;
    const isCurrentInspection = () => inspectionGeneration === workBoardInspectionGenerationRef.current;
    setWorkBoardEvidenceStatus("Loading workflow evidence for the task's immutable run link.");
    if (!ownerSessionId) {
      const message = "Task workflow evidence is unavailable because the task's canonical owner session is missing.";
      setWorkBoardEvidenceStatus(message);
      setOperatorStatus(message);
      return;
    }
    focusPane("workflows_pane");
    setOperatorStatus("Loading workflow evidence for the task's immutable run link.");
    void wfRuns.loadBoardBoundWorkflowRun(workflowRunId, ownerSessionId, isCurrentInspection).then(({ workflow, status }) => {
      if (!isCurrentInspection()) return;
      if (!workflow) {
        const message = wfRuns.boardWorkflowEvidenceUnavailable(status);
        setWorkBoardEvidenceStatus(message);
        setOperatorStatus(message);
        return;
      }
      setSelectedInspector({ kind: "workflow", workflow });
      setWorkBoardEvidenceStatus(null);
    }).catch(() => {
      if (!isCurrentInspection()) return;
      const message = "Workflow evidence could not be loaded. Refresh workflow evidence and retry.";
      setWorkBoardEvidenceStatus(message);
      setOperatorStatus(message);
    });
  }
  useEffect(() => {
    const pending = partialPresentation.current;
    if (!pending) return;
    const artifact = selectedInspector?.kind === "artifact" ? selectedInspector.artifact as BoardArtifactRecord : null;
    const key = partialInspectionKey(pending.binding);
    if (pending.current() && visibleSections.inspector && artifact?.partialReceiptBinding
      && partialInspectionKey(artifact.partialReceiptBinding) === key
      && partialReceiptElement.current?.dataset.partialReceipt === key) {
      partialPresentation.current = null;
      pending.resolve({ binding: pending.binding, presented: true });
    } else if (!pending.current() || (artifact && artifact.partialReceiptBinding && partialInspectionKey(artifact.partialReceiptBinding) !== key)) {
      partialPresentation.current = null; pending.resolve(null);
    }
  }, [selectedInspector, visibleSections.inspector, cockpitData.operatorAuth.status, cockpitData.operatorAuth.principalId, cockpitData.operatorAuth.sessionId]);

  async function inspectPartialArtifactReceipt({ binding, signal }: PartialArtifactInspectionRequest): Promise<PartialArtifactInspectionReceipt | null> {
    const inspectionGeneration = ++workBoardInspectionGenerationRef.current;
    partialPresentation.current?.resolve(null); partialPresentation.current = null;
    const current = () => !signal.aborted && cockpitData.cockpitMountedRef.current
      && inspectionGeneration === workBoardInspectionGenerationRef.current
      && currentPartialOwner.current.status === "authenticated"
      && currentPartialOwner.current.principalId === binding.ownerPrincipalId
      && currentPartialOwner.current.sessionId === binding.ownerSessionId;
    if (!current()) return null;
    const output = binding.output;
    setWorkBoardEvidenceStatus("Loading the exact authenticated partial artifact receipt.");
    const reference = { artifact_id: output.artifact_id, content_sha256: output.content_sha256 };
    try {
      const { job, workflow } = await wfRuns.loadBoardBoundWorkflowRun(output.child_job_id, binding.ownerSessionId, current, null, null, binding);
      if (!current()) return null;
      if (!job || !workflow || !partialJobHasExactReceipt(job, binding)) throw Error("Exact partial artifact receipt or child lineage is unavailable.");
      const artifact = resolveWorkBoardArtifact(workflow.artifacts, reference, { ownerSessionId: binding.ownerSessionId, workflowRunId: output.child_job_id });
      if (!artifact || artifact.sizeBytes !== output.size_bytes) throw Error("Exact partial artifact metadata is unavailable.");
      return await new Promise(resolve => {
        const pending = { binding, current, resolve };
        partialPresentation.current = pending;
        const abort = () => { if (partialPresentation.current === pending) partialPresentation.current = null; resolve(null); };
        signal.addEventListener("abort", abort, { once: true });
        pending.resolve = value => { signal.removeEventListener("abort", abort); resolve(value); };
        setSelectedInspector({ kind: "artifact", artifact: { ...artifact, partialReceiptBinding: binding } as BoardArtifactRecord });
        focusPane("inspector_pane");
        setWorkBoardEvidenceStatus(null);
      });
    } catch (error) {
      if (current()) { const message = (error as Error).message; setWorkBoardEvidenceStatus(message); setOperatorStatus(message); }
      return null;
    }
  }

  function inspectWorkBoardArtifact(request: WorkBoardArtifactInspectRequest) {
    const inspectionGeneration = ++workBoardInspectionGenerationRef.current;
    const isCurrentInspection = () => inspectionGeneration === workBoardInspectionGenerationRef.current;
    setWorkBoardEvidenceStatus(null);
    const { reference, ownerSessionId, workflowRunId, parentWorkflowRunId } = request;
    const expectedParentWorkflowRunId = parentWorkflowRunId && parentWorkflowRunId !== workflowRunId
      ? parentWorkflowRunId
      : null;
    if (workflowRunId) {
      if (!ownerSessionId) {
        const message = "Task workflow evidence is unavailable because the task's canonical owner session is missing.";
        setWorkBoardEvidenceStatus(message);
        setOperatorStatus(message);
        return;
      }
      focusPane("workflows_pane");
      setWorkBoardEvidenceStatus("Loading workflow evidence for the task's immutable run link.");
      setOperatorStatus("Loading workflow evidence for the task's immutable run link.");
      void wfRuns.loadBoardBoundWorkflowRun(workflowRunId, ownerSessionId, isCurrentInspection, reference, reference).then(({ job, workflow, status, browserResultRequested, browserResult, calendarResultRequested, calendarResult }) => {
        if (!isCurrentInspection()) return;
        if (!job || !workflow) {
          const message = wfRuns.boardWorkflowEvidenceUnavailable(status);
          setWorkBoardEvidenceStatus(message);
          setOperatorStatus(message);
          return;
        }
        if (expectedParentWorkflowRunId && workflow.parentRunIdentity !== expectedParentWorkflowRunId) {
          const message = "Task child workflow evidence is hidden because its parent does not match the task's immutable run link.";
          setWorkBoardEvidenceStatus(message);
          setOperatorStatus(message);
          return;
        }
        if (!boardBoundJobMatchesReference(job, reference)) {
          const message = "The task's linked artifact is unavailable in the authenticated durable job evidence. Refresh the task and retry.";
          setWorkBoardEvidenceStatus(message);
          setOperatorStatus(message);
          return;
        }
        const artifact = resolveWorkBoardArtifact(workflow.artifacts, reference, { ownerSessionId, workflowRunId });
        if (artifact) {
          const selectedArtifact: BoardArtifactRecord = {
            ...artifact,
            ...(browserResultRequested
              ? { browserResultRequested: true, browserResult: browserResult ?? null }
              : {}),
            ...(calendarResultRequested
              ? { calendarResultRequested: true, calendarResult: calendarResult ?? null }
              : {}),
          };
          setSelectedInspector({ kind: "artifact", artifact: selectedArtifact });
          focusPane("inspector_pane");
        } else {
          setSelectedInspector({ kind: "workflow", workflow });
        }
        setWorkBoardEvidenceStatus(null);
      }).catch(() => {
        if (!isCurrentInspection()) return;
        const message = "Workflow evidence could not be loaded. Refresh workflow evidence and retry.";
        setWorkBoardEvidenceStatus(message);
        setOperatorStatus(message);
      });
      return;
    }

    const artifact = resolveWorkBoardArtifact(artifacts, reference, { ownerSessionId, workflowRunId: null });
    if (artifact) {
      setSelectedInspector({ kind: "artifact", artifact });
      focusPane("inspector_pane");
      setWorkBoardEvidenceStatus(null);
      return;
    }
    focusPane("inspector_pane");
    const message = `Exact task evidence ${reference.file_path ?? reference.target_path ?? reference.artifact_id ?? reference.effect_id ?? "reference"} is not in the current session index. Refresh activity and workflow evidence, then inspect again.`;
    setWorkBoardEvidenceStatus(message);
    setOperatorStatus(message);
  }

  function inspectGuardianInboxArtifact(
    reference: GuardianInboxEvidenceRef,
    preview?: GuardianInboxEvidencePreview,
  ) {
    const currentOwnerSession = cockpitData.operatorAuth.sessionId;
    const ownerSessionId = reference.owner_session_id ?? preview?.owner_session_id ?? currentOwnerSession;
    const contentSha256 = reference.content_sha256 ?? reference.sha256 ?? preview?.sha256 ?? null;
    if (!currentOwnerSession || !ownerSessionId || ownerSessionId !== currentOwnerSession) {
      setOperatorStatus("Guardian evidence is unavailable because its canonical owner session does not match this operator session.");
      return;
    }
    if (preview?.owner_session_id && preview.owner_session_id !== currentOwnerSession) {
      setOperatorStatus("Guardian evidence preview is unavailable because its owner session does not match this operator session.");
      return;
    }
    if (preview?.artifact_id && preview.artifact_id !== reference.artifact_id) {
      setOperatorStatus("Guardian evidence preview is unavailable because its artifact identity does not match the verified reference.");
      return;
    }
    if (preview?.sha256 && contentSha256 && preview.sha256.toLowerCase() !== contentSha256.toLowerCase()) {
      setOperatorStatus("Guardian evidence preview is unavailable because its digest does not match the verified reference.");
      return;
    }
    const artifactId = reference.artifact_id ?? preview?.artifact_id;
    const filePath = reference.file_path ?? preview?.file_path;
    if (!artifactId || !filePath || !contentSha256 || !/^[a-f0-9]{64}$/i.test(contentSha256)) {
      setOperatorStatus("Guardian evidence is unavailable because its verified artifact metadata is incomplete.");
      return;
    }
    const workflowRunId = reference.workflow_run_id ?? preview?.workflow_run_id ?? null;
    const artifact: ArtifactRecord = {
      id: artifactId,
      source: "authenticated guardian inbox evidence",
      filePath,
      sessionId: currentOwnerSession,
      createdAt: reference.last_verified_at ?? new Date().toISOString(),
      summary: preview?.text ?? "Verified Guardian evidence preview unavailable; refresh the inbox detail.",
      artifactType: reference.artifact_type ?? preview?.artifact_type ?? "guardian_evidence",
      producer: "guardian.research-watch.v1",
      runId: workflowRunId,
      contentSha256,
      trustBoundary: {
        owner_session_id: currentOwnerSession,
        workflow_run_id: workflowRunId,
        trust: preview?.trust ?? "verified_metadata_only",
        source: "authenticated_guardian_inbox_detail",
      },
      recoveryHint: preview ? null : "Refresh Guardian evidence details to load the bounded redacted preview.",
    };
    setSelectedInspector({ kind: "artifact", artifact });
    focusPane("inspector_pane");
  }

  return {
    workBoardEvidenceStatus, inspectWorkBoardWorkflowRun, inspectPartialArtifactReceipt,
    inspectWorkBoardArtifact, inspectGuardianInboxArtifact,
  };
}
