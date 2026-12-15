import { type Dispatch, type SetStateAction, useEffect } from "react";
import type { Approvals } from "../../../hooks/useApprovals";
import type { ArtifactActions } from "../../../hooks/useArtifactActions";
import type { ExtensionStudioState } from "../../../hooks/useExtensionStudio";
import type { WorkflowRuns } from "../../../hooks/useWorkflowRuns";
import { isEditableTarget } from "../cockpitViewHelpers";
import { canOpenLedgerThread } from "../cockpitViewShared";
import type {
  InspectorSelection,
  OperatorEvidenceEntry,
  OperatorTriageEntry,
  OperatorWorkflowEntry,
} from "../cockpitViewTypes";
import type { CockpitPaneId } from "../layouts";
import type { CockpitCommands } from "./useCockpitCommands";
import type { OperatorEntries } from "./useOperatorEntries";

export interface OperatorTriageActionsInputs {
  setSelectedInspector: Dispatch<SetStateAction<InspectorSelection | null>>;
  wfRuns: WorkflowRuns;
  approvals: Approvals;
  artifactActions: ArtifactActions;
  studio: ExtensionStudioState;
  entries: OperatorEntries;
  focusPane: (paneId: CockpitPaneId) => void;
  sessionId: string | null;
  knownSessionIds: Set<string>;
  openThread: CockpitCommands["openThread"];
  queueThreadDraft: CockpitCommands["queueThreadDraft"];
  queueComposerDraft: CockpitCommands["queueComposerDraft"];
  paletteOpen: boolean;
  setPaletteOpen: Dispatch<SetStateAction<boolean>>;
  windowsMenuOpen: boolean;
}

/**
 * Actions on the operator terminal's entries, and the operator keyboard shortcuts
 * (Ctrl/Cmd+K and Shift+letter). Called where the shortcut effect used to sit. Moved verbatim from CockpitView (#1529).
 */
export function useOperatorTriageActions({
  setSelectedInspector, wfRuns, approvals, artifactActions, studio, focusPane, sessionId, knownSessionIds,
  openThread, queueThreadDraft, queueComposerDraft, paletteOpen, setPaletteOpen, windowsMenuOpen,
  entries: {
    primaryTriageEntry, primaryApprovalTriageEntry, primaryWorkflowTriageEntry, primaryEvidenceEntry,
    primaryWorkflowSupervisionEntry,
  },
}: OperatorTriageActionsInputs) {
  function inspectOperatorTriageEntry(entry: OperatorTriageEntry | null | undefined) {
    if (!entry) return;
    if (entry.approval) {
      setSelectedInspector({ kind: "approval", approval: entry.approval });
      return;
    }
    if (entry.workflow) {
      wfRuns.inspectWorkflowRun(entry.workflow);
      return;
    }
    if (entry.recoveryAction && !entry.route) {
      focusPane("operator_surface_pane");
      return;
    }
    focusPane("desktop_shell_pane");
  }
  function continueOperatorTriageEntry(entry: OperatorTriageEntry | null | undefined) {
    if (!entry) return;
    if (entry.workflow) {
      wfRuns.continueWorkflowRun(entry.workflow);
      return;
    }
    if (entry.continueMessage) {
      void queueThreadDraft(entry.continueMessage, entry.threadId ?? undefined);
    }
  }
  function approveOperatorTriageEntry(entry: OperatorTriageEntry | null | undefined) {
    if (!entry?.approval) return;
    void approvals.handleApprovalDecision(entry.approval, "approve");
  }
  function openOperatorTriageThread(entry: OperatorTriageEntry | null | undefined) {
    if (!entry?.threadId || !canOpenLedgerThread(entry.threadId, sessionId, knownSessionIds)) return;
    void openThread(entry.threadId);
  }
  function redirectOperatorWorkflowEntry(entry: OperatorTriageEntry | null | undefined) {
    if (!entry?.workflow) return;
    queueComposerDraft(wfRuns.buildWorkflowRedirectDraft(entry.workflow));
  }
  function inspectOperatorEvidenceEntry(entry: OperatorEvidenceEntry | null | undefined) {
    if (!entry) return;
    if (entry.approval) {
      setSelectedInspector({ kind: "approval", approval: entry.approval });
      return;
    }
    if (entry.artifact) {
      setSelectedInspector({ kind: "artifact", artifact: entry.artifact });
      return;
    }
    if (entry.trace) {
      setSelectedInspector({ kind: "trace", message: entry.trace });
    }
  }
  function inspectOperatorWorkflowEntry(entry: OperatorWorkflowEntry | null | undefined) {
    if (!entry) return;
    wfRuns.inspectWorkflowRun(entry.workflow);
  }
  function continueOperatorWorkflowEntry(entry: OperatorWorkflowEntry | null | undefined) {
    if (!entry) return;
    wfRuns.continueWorkflowRun(entry.workflow);
  }
  function openOperatorWorkflowThread(entry: OperatorWorkflowEntry | null | undefined) {
    if (!entry?.threadId || !canOpenLedgerThread(entry.threadId, sessionId, knownSessionIds)) return;
    void openThread(entry.threadId);
  }
  useEffect(() => {
    const handleOperatorShortcut = (event: KeyboardEvent) => {
      const key = event.key.toLowerCase();
      if ((event.ctrlKey || event.metaKey) && key === "k") {
        event.preventDefault();
        setPaletteOpen(true);
        return;
      }
      if (paletteOpen || studio.studioOpen || windowsMenuOpen || isEditableTarget(event.target)) return;
      if (!event.shiftKey || event.altKey || event.ctrlKey || event.metaKey) return;
      if (key === "k") {
        event.preventDefault();
        setPaletteOpen(true);
      } else if (key === "i") {
        event.preventDefault();
        inspectOperatorTriageEntry(primaryTriageEntry);
      } else if (key === "a") {
        event.preventDefault();
        approveOperatorTriageEntry(primaryApprovalTriageEntry);
      } else if (key === "c") {
        event.preventDefault();
        continueOperatorTriageEntry(primaryTriageEntry);
      } else if (key === "o") {
        event.preventDefault();
        openOperatorTriageThread(primaryTriageEntry);
      } else if (key === "r") {
        event.preventDefault();
        redirectOperatorWorkflowEntry(primaryWorkflowTriageEntry);
      } else if (key === "e") {
        event.preventDefault();
        inspectOperatorEvidenceEntry(primaryEvidenceEntry);
      } else if (key === "f") {
        event.preventDefault();
        artifactActions.queueWorkflowLatestFailureContext(artifactActions.primaryWorkflowShortcutTarget());
      } else if (key === "w") {
        event.preventDefault();
        artifactActions.inspectPrimaryWorkflowEntry();
      } else if (key === "h") {
        event.preventDefault();
        inspectOperatorWorkflowEntry(primaryWorkflowSupervisionEntry);
      } else if (key === "l") {
        event.preventDefault();
        wfRuns.inspectLatestWorkflowBranch(artifactActions.primaryWorkflowShortcutTarget());
      } else if (key === "b") {
        event.preventDefault();
        wfRuns.inspectWorkflowBestContinuation(artifactActions.primaryWorkflowShortcutTarget());
      } else if (key === "n") {
        event.preventDefault();
        wfRuns.continueWorkflowBestContinuation(artifactActions.primaryWorkflowShortcutTarget());
      } else if (key === "g") {
        event.preventDefault();
        wfRuns.queueWorkflowBestContinuationComparison(artifactActions.primaryWorkflowShortcutTarget());
      } else if (key === "u") {
        event.preventDefault();
        artifactActions.queueWorkflowOutputContext(artifactActions.primaryWorkflowShortcutTarget());
      } else if (key === "p") {
        event.preventDefault();
        artifactActions.queueWorkflowFamilyPlan(artifactActions.primaryWorkflowShortcutTarget());
      } else if (key === "t") {
        event.preventDefault();
        artifactActions.queueWorkflowRecoveryDraft(artifactActions.primaryWorkflowShortcutTarget());
      } else if (key === "m") {
        event.preventDefault();
        artifactActions.inspectPrimaryArtifactEntry();
      } else if (key === "s") {
        event.preventDefault();
        artifactActions.openPrimaryArtifactSourceRun();
      } else if (key === "d") {
        event.preventDefault();
        artifactActions.continuePrimaryArtifactSourceRun();
      } else if (key === "q") {
        event.preventDefault();
        artifactActions.queuePrimaryArtifactSourceFailure();
      } else if (key === "x") {
        event.preventDefault();
        artifactActions.queuePrimaryArtifactRelatedOutputComparison();
      } else if (key === "j") {
        event.preventDefault();
        artifactActions.queueArtifactFollowOnPlan(artifactActions.primaryArtifactShortcutTarget());
      } else if (key === "y") {
        event.preventDefault();
        artifactActions.queueArtifactTopFollowOnWorkflowDraft(artifactActions.primaryArtifactShortcutTarget());
      }
    };
    window.addEventListener("keydown", handleOperatorShortcut);
    return () => window.removeEventListener("keydown", handleOperatorShortcut);
  }, [
    approveOperatorTriageEntry,
    continueOperatorTriageEntry,
    continueOperatorWorkflowEntry,
    inspectOperatorEvidenceEntry,
    inspectOperatorTriageEntry,
    inspectOperatorWorkflowEntry,
    openOperatorTriageThread,
    openOperatorWorkflowThread,
    paletteOpen,
    primaryApprovalTriageEntry,
    primaryEvidenceEntry,
    primaryWorkflowSupervisionEntry,
    primaryTriageEntry,
    primaryWorkflowTriageEntry,
    wfRuns.inspectLatestWorkflowBranch,
    artifactActions.inspectPrimaryArtifactEntry,
    wfRuns.inspectWorkflowBestContinuation,
    artifactActions.inspectPrimaryWorkflowEntry,
    wfRuns.continueWorkflowBestContinuation,
    artifactActions.continuePrimaryArtifactSourceRun,
    artifactActions.openPrimaryArtifactSourceRun,
    artifactActions.queueArtifactFollowOnPlan,
    artifactActions.queuePrimaryArtifactRelatedOutputComparison,
    artifactActions.queuePrimaryArtifactSourceFailure,
    artifactActions.queueArtifactTopFollowOnWorkflowDraft,
    wfRuns.queueWorkflowBestContinuationComparison,
    artifactActions.queueWorkflowFamilyPlan,
    artifactActions.queueWorkflowLatestFailureContext,
    artifactActions.queueWorkflowRecoveryDraft,
    artifactActions.primaryArtifactShortcutTarget,
    artifactActions.primaryWorkflowShortcutTarget,
    artifactActions.queueWorkflowOutputContext,
    redirectOperatorWorkflowEntry,
    studio.studioOpen,
    wfRuns.workflowRunsWithArtifacts,
    windowsMenuOpen,
  ]);

  return {
    inspectOperatorTriageEntry, continueOperatorTriageEntry, approveOperatorTriageEntry, openOperatorTriageThread,
    redirectOperatorWorkflowEntry, inspectOperatorEvidenceEntry, inspectOperatorWorkflowEntry,
    continueOperatorWorkflowEntry, openOperatorWorkflowThread,
  };
}

export type OperatorTriageActions = ReturnType<typeof useOperatorTriageActions>;
