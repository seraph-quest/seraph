import { CoachPane } from "../coach/CoachPane";
import { useCoachSection } from "../../hooks/useCoachSection";
import { useCoachPaletteRecords } from "../../hooks/useCoachPaletteRecords";
import { RuntimeOwnerBanner } from "./RuntimeOwnerBanner";
import { HomeMethodInspection } from "./HomeMethodInspection";
import type { HomeTarget } from "../../lib/homeContinuation";
import { EffectiveGrantsPanel } from "../settings/EffectiveGrantsPanel";
import { DocumentReader } from "./DocumentReader";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { appEventBus } from "../../lib/appEventBus";
import { useOptionalOperatorAuth } from "../auth/OperatorAuthGate";
import { useWorkflowRuns } from "../../hooks/useWorkflowRuns";
import { useArtifactLineage } from "../../hooks/useArtifactLineage";
import { useArtifactActions } from "../../hooks/useArtifactActions";
import { useCapabilityActions } from "../../hooks/useCapabilityActions";
import { useGithubFollowthrough } from "../../hooks/useGithubFollowthrough";
import { useApprovals } from "../../hooks/useApprovals";
import { useCockpitData } from "../../hooks/useCockpitData";
import { useAttentionNavigation } from "../../hooks/useAttentionNavigation";
import { useMoreMenuItems } from "../../hooks/useMoreMenuItems";
import { useChatStore } from "../../stores/chatStore";
import { useQuestStore } from "../../stores/questStore";
import { useCockpitLayoutStore } from "../../stores/cockpitLayoutStore";
import type { CockpitSection } from "../../stores/cockpitLayoutStore";
import { usePanelLayoutStore } from "../../stores/panelLayoutStore";
import type {
  CanonicalMemoryLink,
  GuardianInboxItem,
  WorkBoardTask,
} from "../../types";
import {
  collectArtifacts,
} from "./inspector";
import {
  COCKPIT_PANES,
  COCKPIT_LAYOUTS,
  getCockpitLayout,
  getDefaultPaneVisibility,
  type CockpitPaneId,
} from "./layouts";
import { GuardianInboxPanel, type GuardianInboxPanelHandle } from "./GuardianInboxPanel";
import { CockpitSectionNav } from "./CockpitSectionNav";
import { CockpitHome } from "./CockpitHome";
import { ReportsPanel } from "./ReportsPanel";
import { GuardianCandidateInspector } from "./GuardianCandidateInspector";
import { CanonicalMemoryPanel } from "./CanonicalMemoryPanel";
import { ProcedureV2Review } from "./ProcedureV2Review";
import {
  redactApprovalText,
} from "./cockpitAuthority";
import { SeraphPresencePane } from "./SeraphPresencePane";
import { CockpitStatusMenu } from "./CockpitStatusMenu";
import { CockpitMoreMenu } from "./CockpitMoreMenu";
import { CockpitConversationDock, conversationWindowMeta } from "./CockpitConversationDock";
import { OnboardingDock } from "./OnboardingDock";
import { ExtensionStudioOverlay } from "./ExtensionStudioOverlay";
import { Fold } from "../ui";
import { ConnectionsOverview } from "./ConnectionsOverview";
import { useGoalsInlineHost } from "../quest/QuestPanel";
import { openSettingsSection } from "../../lib/settingsNavigation";
import { CockpitPaneMessage } from "./CockpitPaneMessage";
import "./CockpitShell.css";
import { TelegramCaptureControl } from "./TelegramCaptureControl";
import { ChannelOutputReview } from "./ChannelOutputReview";
import { ChannelTaskReview } from "./ChannelTaskReview";
import { WorkBoardPanel } from "./WorkBoardPanel";
import { activitySpendBucketLabel, canOpenLedgerThread, formatAge, formatContinuityLabel, formatUsd } from "./cockpitViewShared";
import { OperatorSurfacePane, useOperatorSurfaceState } from "./OperatorSurfacePane";
import { GuardianStatePane } from "./GuardianStatePane";
import { WorkflowTimelinePane } from "./WorkflowTimelinePane";
import { CommandPalette } from "./CommandPalette";
import { WindowsMenuDrawer } from "./WindowsMenuDrawer";
import { InspectorPane } from "./InspectorPane";
import { PendingApprovalsPane } from "./PendingApprovalsPane";
import { activeGoalCandidates, collectGoalTitles, findCurrentGoal } from "./goalHelpers";
import { ACTIVITY_LEDGER_FILTERS, activityCategoryLabel, activityGroupActionTarget, activityInspectorEntity } from "./activityLedgerModel";
import { COCKPIT_SECTION_LABELS, COCKPIT_WINDOW_HINTS, pendingApprovalCountLabel } from "./cockpitConstants";
import { readRunbookMacros, writeRunbookMacros } from "./runbookMacros";

import type {
  RunbookInfo,
  InspectorSelection,
} from "./cockpitViewTypes";
import {
  labelForRole,
  isPresenceReachBlocked,
  continuityBoundaryParts,
} from "./cockpitViewHelpers";
import { CockpitWorkspaceWindow, WorkspaceDockedContext } from "./CockpitWorkspaceWindow";
import { useCockpitMountedEffect } from "../../hooks/useCockpitData";
import { useExtensionStudio, useExtensionStudioOpenRefresh, useExtensionStudioSelectionEffects } from "../../hooks/useExtensionStudio";
import { useCockpitCommands } from "./hooks/useCockpitCommands";
import { useCockpitContinuity } from "./hooks/useCockpitContinuity";
import { useOperatorDeepPanes } from "./hooks/useOperatorDeepPanes";
import { useCockpitSectionRefresh } from "./hooks/useCockpitSectionRefresh";
import { useCockpitWindowEvents } from "./hooks/useCockpitWindowEvents";
import { useWorkBoardInspection, useWorkBoardInspectionRefs } from "./hooks/useWorkBoardInspection";
import { useCapabilityRepair } from "./hooks/useCapabilityRepair";
import { useShellStatus } from "./hooks/useShellStatus";
import { useOperatorEntries } from "./hooks/useOperatorEntries";
import { useOutcomeSummaries } from "./hooks/useOutcomeSummaries";
import { useOperatorTriageActions } from "./hooks/useOperatorTriageActions";
import { useDeepLoadRenderers, useGuardianStateCallbacks, useOperatorSurfaceCallbacks, useWorkflowTimelineCallbacks } from "./hooks/usePaneCallbacks";

interface CockpitViewProps {
  onSend: (message: string) => boolean | void | Promise<boolean | void>;
  onSkipOnboarding?: () => void | boolean | Promise<boolean | void>;
}

export function CockpitView({ onSend, onSkipOnboarding }: CockpitViewProps) {
  const [selectedInspector, setSelectedInspector] = useState<InspectorSelection | null>(null);
  const [libraryInspectorOpen, setLibraryInspectorOpen] = useState(false);
  const [guardianSelection, setGuardianSelection] = useState<{ ownerKey: string | null; item: GuardianInboxItem } | null>(null);
  const guardianInboxRef = useRef<GuardianInboxPanelHandle | null>(null);
  const [focusTaskId, setFocusTaskId] = useState<string | null>(null);
  const [channelOutputHandle, setChannelOutputHandle] = useState<string | null>(() =>
    new URLSearchParams(window.location.search).get("channel_output"));
  const channelOutputInspectionRef = useRef<{ generation: number; taskId: string } | null>(null);
  const [channelReviewHandle, setChannelReviewHandle] = useState<string | null>(() =>
    new URLSearchParams(window.location.search).get("channel_review"));
  const channelReviewTaskRef = useRef<string | null>(null);
  const [discardChannelReviewTaskId, setDiscardChannelReviewTaskId] = useState<string | null>(null);
  useEffect(() => {
    const refreshHandle = () => {
      const query = new URLSearchParams(window.location.search);
      setChannelOutputHandle(query.get("channel_output"));
      setChannelReviewHandle(query.get("channel_review"));
    };
    window.addEventListener("popstate", refreshHandle);
    return () => window.removeEventListener("popstate", refreshHandle);
  }, []);
  const sessionId = useChatStore((s) => s.sessionId);

  const cockpitData = useCockpitData({ sessionId });

  const attentionAuth = useOptionalOperatorAuth();
  const attentionSession = attentionAuth?.session;
  const attentionOwner = attentionSession && Date.parse(attentionSession.absolute_expires_at) > Date.now() && Date.parse(attentionSession.idle_expires_at) > Date.now()
    ? { principalId: attentionSession.principal_id, sessionId: attentionSession.session_id }
    : cockpitData.operatorAuth.status === "authenticated" && !attentionAuth && cockpitData.operatorAuth.principalId && cockpitData.operatorAuth.sessionId && cockpitData.operatorAuth.expiresAt && Date.parse(cockpitData.operatorAuth.expiresAt) > Date.now()
      ? { principalId: cockpitData.operatorAuth.principalId, sessionId: cockpitData.operatorAuth.sessionId } : null;
  const attentionNavigation = useAttentionNavigation(attentionOwner);
  useCockpitMountedEffect(cockpitData.cockpitMountedRef);
  const attentionOwnerKey = attentionOwner ? `${attentionOwner.principalId}:${attentionOwner.sessionId}` : null;
  const [homeInspection, setHomeInspection] = useState<{ ownerKey: string; target: HomeTarget; focusId: string | null } | null>(null);
  const currentHomeInspection = homeInspection?.ownerKey === attentionOwnerKey ? homeInspection : null;
  const selectedGuardianCandidate = guardianSelection?.ownerKey === attentionOwnerKey ? guardianSelection.item : null;
  const setSelectedGuardianCandidate = useCallback((item: GuardianInboxItem | null) => {
    setGuardianSelection(item ? { ownerKey: attentionOwnerKey, item } : null);
  }, [attentionOwnerKey]);
  const refreshSelectedGuardianCandidate = useCallback((itemId: string, item: GuardianInboxItem | null) => {
    setGuardianSelection((current) => current?.ownerKey === attentionOwnerKey && current.item.id === itemId
      ? item ? { ownerKey: attentionOwnerKey, item } : null
      : current);
  }, [attentionOwnerKey]);
  const [selectedProcedureSourceTask, setSelectedProcedureSourceTask] = useState<WorkBoardTask | null>(null);
  const continuity = useCockpitContinuity({ cockpitData, sessionId });
  const {
    daemonPresence, desktopNotifications, queuedInsights, recentInterventions, desktopRouteStatuses,
    continuityImportedReach, continuitySourceAdapters, continuityPresenceSurfaces, continuitySummary,
    continuityThreads, continuityRecoveryActions, loadPresenceContinuity, interventionsForWorkflow,
  } = continuity;
  const [savedRunbooks, setSavedRunbooks] = useState<RunbookInfo[]>(() => readRunbookMacros());
  const deepPanes = useOperatorDeepPanes({ cockpitData, sessionId });
  const {
    activitySummary, operatorBenchmarkProof, operatorGuardianState, guardianMemoryLiveControl,
    operatorM8GuardianBrain, activityFilter, setActivityFilter, loadActivityLedger, loadGuardianMemory,
    visibleActivityGroups, activitySpendByCapabilityFamily, activitySpendByRuntimePath,
  } = deepPanes;
  const operatorSurfaceState = useOperatorSurfaceState();
  const goalLoopRequestKeyRef = useRef<string | null>(null);
  const inspectionRefs = useWorkBoardInspectionRefs({ cockpitData });
  const { workBoardInspectionGenerationRef, partialReceiptElement } = inspectionRefs;
  const [operatorStatus, setOperatorStatus] = useState<string | null>(null);
  const [onboardingActionStatus, setOnboardingActionStatus] = useState<string | null>(null);
  // The onboarding notice is a slim, dismissible dock banner (#1172); Skip
  // onboarding stays reachable from the More menu while onboarding is active.
  const [onboardingNoticeDismissed, setOnboardingNoticeDismissed] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [paletteQuery, setPaletteQuery] = useState("");
  const [windowsMenuOpen, setWindowsMenuOpen] = useState(false);
  // The section view is intentionally quiet. The existing draggable windows
  // remain available through the explicit Windows control for operators who
  // need the full diagnostic workspace.
  const [advancedWorkspaceOpen, setAdvancedWorkspaceOpen] = useState(false);
  const [libraryCapabilitiesOpen, setLibraryCapabilitiesOpen] = useState(false);
  const windowsMenuRef = useRef<HTMLDivElement | null>(null);
  const activeLayoutId = useCockpitLayoutStore((s) => s.activeLayoutId);
  const savedSection = useCockpitLayoutStore((s) => s.activeSection);
  const coach = useCoachSection({ savedSection, runtimeReceipt: cockpitData.runtimeReceipt, attentionOwnerKey });
  const { coachAvailable, activeSection, coachPaletteRecord } = coach;
  const paneVisibility = useCockpitLayoutStore((s) => s.paneVisibility);
  const savedPaneVisibility = useCockpitLayoutStore((s) => s.savedPaneVisibility);
  const setLayout = useCockpitLayoutStore((s) => s.setLayout);
  const setPaneVisible = useCockpitLayoutStore((s) => s.setPaneVisible);
  const togglePaneVisible = useCockpitLayoutStore((s) => s.togglePaneVisible);
  const savePaneVisibility = useCockpitLayoutStore((s) => s.savePaneVisibility);
  const showAllPanes = useCockpitLayoutStore((s) => s.showAllPanes);
  const hideNonCorePanes = useCockpitLayoutStore((s) => s.hideNonCorePanes);
  const applyCockpitLayout = usePanelLayoutStore((s) => s.applyCockpitLayout);
  const saveCockpitLayout = usePanelLayoutStore((s) => s.saveCockpitLayout);
  const resetCockpitLayout = usePanelLayoutStore((s) => s.resetCockpitLayout);
  const bringToFront = usePanelLayoutStore((s) => s.bringToFront);
  const syncCockpitPaneStack = usePanelLayoutStore((s) => s.syncCockpitPaneStack);
  const setActiveSection = useCockpitLayoutStore((s) => s.setActiveSection);
  const chatDockOpen = useCockpitLayoutStore((s) => s.chatDockOpen);
  const setChatDockOpen = useCockpitLayoutStore((s) => s.setChatDockOpen);
  const setGoalsInlineHost = useGoalsInlineHost((s) => s.setHost);

  const legacyWorkspaceVisible = advancedWorkspaceOpen
    || activeSection === "work"
    || activeSection === "connections"
    || (activeSection === "library" && (libraryInspectorOpen || libraryCapabilitiesOpen));

  const messages = useChatStore((s) => s.messages);
  const sessions = useChatStore((s) => s.sessions);
  const sessionContinuity = useChatStore((s) => s.sessionContinuity);
  const connectionStatus = useChatStore((s) => s.connectionStatus);
  const isAgentBusy = useChatStore((s) => s.isAgentBusy);
  const ambientState = useChatStore((s) => s.ambientState);
  const cockpitHintsEnabled = useChatStore((s) => s.cockpitHintsEnabled);
  const agentVisual = useChatStore((s) => s.agentVisual);
  const onboardingCompleted = useChatStore((s) => s.onboardingCompleted);
  const restoreLastSession = useChatStore((s) => s.restoreLastSession);
  const switchSession = useChatStore((s) => s.switchSession);
  const newSession = useChatStore((s) => s.newSession);
  const clearSessionContinuity = useChatStore((s) => s.clearSessionContinuity);
  const setQuestPanelOpen = useChatStore((s) => s.setQuestPanelOpen);
  const setSettingsPanelOpen = useChatStore((s) => s.setSettingsPanelOpen);
  const commands = useCockpitCommands({ cockpitData, onSend, isAgentBusy, switchSession, setOperatorStatus });
  const {
    inputRef, composer, setComposer, feedbackState, doctorPlans, submitDisabled, appendOperatorFeed,
    rememberDoctorPlan, sendFeedback, handleSubmit, queueComposerDraft, dismissDesktopNotification,
    dismissAllDesktopNotifications, queueArtifactWorkflowDraft, activateStarterPack, openThread, queueThreadDraft,
    preflightCapability, bootstrapCapability,
  } = commands;

  const handleSkipOnboarding = useCallback(async () => {
    if (!onSkipOnboarding) return;
    setOnboardingActionStatus("Skipping onboarding…");
    try {
      const result = await onSkipOnboarding();
      setOnboardingActionStatus(result === false ? "Could not skip onboarding. Retry when the backend is connected." : "Onboarding skipped.");
    } catch {
      setOnboardingActionStatus("Could not skip onboarding. Retry when the backend is connected.");
    }
  }, [onSkipOnboarding]);

  const dashboard = useQuestStore((s) => s.dashboard);
  const goalTree = useQuestStore((s) => s.goalTree);
  const loadingGoals = useQuestStore((s) => s.loading);
  const goalLoop = useQuestStore((s) => s.goalLoop);
  const goalLoopGoalId = useQuestStore((s) => s.goalLoopGoalId);
  const goalLoopLoading = useQuestStore((s) => s.goalLoopLoading);
  const goalLoopError = useQuestStore((s) => s.goalLoopError);
  const loadGoalLoop = useQuestStore((s) => s.loadGoalLoop);
  const refreshGoals = useQuestStore((s) => s.refresh);
  const activeGoalsForCockpit = useMemo(() => activeGoalCandidates(goalTree), [goalTree]);
  const currentGoal = useMemo(() => findCurrentGoal(goalTree), [goalTree]);

  const handleResetWorkspace = useCallback(() => {
    resetCockpitLayout(activeLayoutId, paneVisibility);
    setWindowsMenuOpen(false);
  }, [activeLayoutId, paneVisibility, resetCockpitLayout]);

  const handleSaveWorkspace = useCallback(() => {
    savePaneVisibility(activeLayoutId);
    saveCockpitLayout(activeLayoutId);
    setOperatorStatus(`Saved ${getCockpitLayout(activeLayoutId).label} workspace`);
    setWindowsMenuOpen(false);
  }, [activeLayoutId, saveCockpitLayout, savePaneVisibility]);

  const handleSelectLayout = useCallback(
    (layoutId: (typeof COCKPIT_LAYOUTS)[keyof typeof COCKPIT_LAYOUTS]["id"]) => {
      const nextVisibility = savedPaneVisibility[layoutId] ?? getDefaultPaneVisibility(layoutId);
      setLayout(layoutId);
      applyCockpitLayout(layoutId, nextVisibility);
      setWindowsMenuOpen(false);
    },
    [applyCockpitLayout, savedPaneVisibility, setLayout],
  );

  const focusPane = useCallback(
    (paneId: CockpitPaneId) => {
      if (!paneVisibility[paneId]) {
        setPaneVisible(paneId, true);
        window.setTimeout(() => bringToFront(paneId), 0);
      } else {
        bringToFront(paneId);
      }
      setWindowsMenuOpen(false);
    },
    [bringToFront, paneVisibility, setPaneVisible],
  );

  const selectCockpitSection = useCallback((section: CockpitSection) => {
    setAdvancedWorkspaceOpen(false);
    setLibraryInspectorOpen(false);
    setLibraryCapabilitiesOpen(false);
    setActiveSection(section);
    if (section === "work") focusPane("work_board_pane");
    // Goals renders inline in the canvas (#1172). The overlay flag is not
    // persisted, so relying on it left a reloaded Goals section empty.
    if (section === "goals") setQuestPanelOpen(false);
    if (section === "connections") {
      setPaneVisible("presence_pane", true);
      focusPane("desktop_shell_pane");
    }
  }, [focusPane, setActiveSection, setPaneVisible, setQuestPanelOpen]);

  const closeWindowPane = useCallback(
    (paneId: CockpitPaneId) => {
      setPaneVisible(paneId, false);
    },
    [setPaneVisible],
  );

  const visiblePaneCount = useMemo(
    () => COCKPIT_PANES.filter((pane) => paneVisibility[pane.id]).length,
    [paneVisibility],
  );

  useEffect(() => {
    void restoreLastSession();
  }, [restoreLastSession]);

  useEffect(() => {
    if (activeSection !== "home") void refreshGoals();
  }, [activeSection, refreshGoals]);

  useEffect(() => {
    const goalId = currentGoal?.id ?? null;
    const goalRevision = currentGoal?.revision ?? null;
    if (!goalId) {
      goalLoopRequestKeyRef.current = null;
      return;
    }
    const requestKey = `${goalId}:${goalRevision ?? "unknown"}`;
    if (goalLoopRequestKeyRef.current === requestKey) return;
    goalLoopRequestKeyRef.current = requestKey;
    void loadGoalLoop(goalId);
  }, [currentGoal?.id, currentGoal?.revision, loadGoalLoop]);

  useEffect(() => {
    writeRunbookMacros(savedRunbooks);
  }, [savedRunbooks]);




  const artifacts = useMemo(() => collectArtifacts(cockpitData.auditEvents), [cockpitData.auditEvents]);
  const currentGoalLoop = currentGoal && goalLoopGoalId === currentGoal.id ? goalLoop : null;
  const latestGoalReceipt = currentGoalLoop?.receipts?.[0] ?? null;

  const latestArtifact = [...artifacts]
    .sort((left, right) => new Date(right.createdAt).getTime() - new Date(left.createdAt).getTime())[0] ?? null;
  const latestGuardianDossier = [...artifacts]
    .filter((artifact) => (
      artifact.artifactType === "guardian_decision_dossier"
      && Boolean(artifact.contentSha256)
      && (!sessionId || !artifact.sessionId || artifact.sessionId === sessionId)
    ))
    .sort((left, right) => new Date(right.createdAt).getTime() - new Date(left.createdAt).getTime())[0] ?? null;

  // Shell-visible data (runtime, observer, approvals, policy modes) is read by



  const github = useGithubFollowthrough({
    operatorAuth: cockpitData.operatorAuth,
    sessionId,
    currentGoal,
    currentGoalLoop,
    latestGuardianDossier,
    pendingApprovals: cockpitData.pendingApprovals,
    refreshCockpit: cockpitData.refreshCockpit,
    fetchCockpitJson: cockpitData.fetchCockpitJson,
    setOperatorStatus,
  });

  const approvals = useApprovals({
    pendingApprovals: cockpitData.pendingApprovals,
    setPendingApprovals: cockpitData.setPendingApprovals,
    approvalLoadState: cockpitData.approvalLoadState,
    setApprovalLoadState: cockpitData.setApprovalLoadState,
    operatorAuth: cockpitData.operatorAuth,
    fetchCockpitJson: cockpitData.fetchCockpitJson,
    focusPane,
    setSelectedInspector,
    setPaneVisible,
    bringToFront,
    setWindowsMenuOpen,
    setAdvancedWorkspaceOpen,
    refreshCockpit: cockpitData.refreshCockpit,
    setOperatorStatus,
    openThread,
    githubFollowthrough: github.githubFollowthrough,
    setGithubFollowthrough: github.setGithubFollowthrough,
  });

  const wfRuns = useWorkflowRuns({
    artifacts,
    workflows: cockpitData.workflows,
    sessionId,
    approvalLoadState: cockpitData.approvalLoadState,
    operatorAuth: cockpitData.operatorAuth,
    activeGoalsForCockpit,
    currentGoal,
    currentGoalLoop,
    latestGoalReceipt,
    deepPaneLoadState: cockpitData.deepPaneLoadState,
    approvalForWorkflow: approvals.approvalForWorkflow,
    fetchCockpitJson: cockpitData.fetchCockpitJson,
    fetchCockpitBatch: cockpitData.fetchCockpitBatch,
    updateDeepPaneState: cockpitData.updateDeepPaneState,
    markDeepPaneLoaded: cockpitData.markDeepPaneLoaded,
    setSelectedInspector,
    setOperatorStatus,
    queueComposerDraft,
    queueThreadDraft,
  });



  const studio = useExtensionStudio({
    extensionPackages: cockpitData.extensionPackages,
    mcpServers: cockpitData.mcpServers,
    skills: cockpitData.skills,
    workflows: cockpitData.workflows,
    refreshCockpit: cockpitData.refreshCockpit,
    appendOperatorFeed,
    openApprovalsPane: approvals.openApprovalsPane,
  });

  const capActions = useCapabilityActions({
    skills: cockpitData.skills,
    mcpServers: cockpitData.mcpServers,
    workflows: cockpitData.workflows,
    extensionPackages: cockpitData.extensionPackages,
    catalogItems: cockpitData.catalogItems,
    starterPacks: cockpitData.starterPacks,
    toolPolicyMode: cockpitData.toolPolicyMode,
    mcpPolicyMode: cockpitData.mcpPolicyMode,
    refreshCockpit: cockpitData.refreshCockpit,
    appendOperatorFeed,
    setOperatorStatus,
    queueComposerDraft,
    rememberDoctorPlan,
    workflowRecoveryAuthority: wfRuns.workflowRecoveryAuthority,
    activateStarterPack,
    handleExtensionLifecycleFailure: studio.handleExtensionLifecycleFailure,
  });

  const sectionRefresh = useCockpitSectionRefresh({
    cockpitData, activeSection, advancedWorkspaceOpen, libraryCapabilitiesOpen, loadPresenceContinuity,
  });

  useCockpitWindowEvents({
    inputRef, setComposer, paletteOpen, setPaletteOpen, windowsMenuOpen, windowsMenuRef, setWindowsMenuOpen,
  });
  useExtensionStudioOpenRefresh(studio, cockpitData.refreshCockpit);

  useEffect(() => {
    syncCockpitPaneStack(paneVisibility);
  }, [paneVisibility, syncCockpitPaneStack]);

  const activeSession = sessions.find((item) => item.id === sessionId) ?? null;
  const visibleSections = useMemo(
    () => {
      if (advancedWorkspaceOpen) {
        return {
          rail:
            paneVisibility.sessions_pane
            || paneVisibility.goals_pane
            || paneVisibility.outputs_pane
            || paneVisibility.approvals_pane,
          guardianState: paneVisibility.guardian_state_pane,
          timeline: paneVisibility.operator_timeline_pane,
          workflows: paneVisibility.workflows_pane,
          workBoard: paneVisibility.work_board_pane,
          interventions: paneVisibility.interventions_pane,
          audit: paneVisibility.audit_pane,
          trace: paneVisibility.trace_pane,
          inspector: paneVisibility.inspector_pane,
          conversation:
            paneVisibility.presence_pane
            || paneVisibility.conversation_pane
            || paneVisibility.desktop_shell_pane
            || paneVisibility.operator_surface_pane,
        };
      }

      return {
        // Goals owns the existing priorities overlay. Its legacy windows stay
        // behind the explicit Windows control rather than reopening the shell.
        rail: false,
        guardianState: false,
        timeline: false,
        workflows: false,
        // Section surfaces do not depend on Windows-layout pane visibility
        // (#1172): a layout that hides a pane must not blank a section.
        workBoard: activeSection === "work",
        interventions: false,
        audit: false,
        trace: false,
        inspector:
          activeSection === "work" || activeSection === "connections" || (activeSection === "library" && libraryInspectorOpen),
        // Connections exposes its existing desktop shell; chat/presence and
        // diagnostics remain available from Windows when explicitly requested.
          conversation:
            activeSection === "connections"
            || (activeSection === "library" && libraryCapabilitiesOpen),
      };
    },
    [activeSection, advancedWorkspaceOpen, libraryCapabilitiesOpen, libraryInspectorOpen, paneVisibility],
  );
  const recentConversation = messages.slice(-18);
  const conversationMessages = useMemo(() => messages.slice(-100), [messages]);
  const latestResponse = useMemo(
    () =>
      [...messages]
        .reverse()
        .find((message) =>
          message.role === "agent"
          || message.role === "error"
          || message.role === "approval"
          || message.role === "proactive",
        ) ?? null,
    [messages],
  );
  const inspection = useWorkBoardInspection({
    refs: inspectionRefs, cockpitData, wfRuns, artifacts, selectedInspector, setSelectedInspector, visibleSections,
    focusPane, setOperatorStatus,
  });
  const {
    workBoardEvidenceStatus, inspectWorkBoardWorkflowRun, inspectPartialArtifactReceipt, inspectWorkBoardArtifact,
    inspectGuardianInboxArtifact,
  } = inspection;
  const repair = useCapabilityRepair({
    wfRuns, capActions, setOperatorStatus, appendOperatorFeed, preflightCapability, bootstrapCapability, queueComposerDraft,
  });
  const {
    renderWorkflowCheckpointControls, renderWorkflowRecoveryControls, executeRunbook, repairWorkflowReplay,
  } = repair;
  // Memoized so the entries built from it keep their identity between renders (#1368).
  const recentTrace = useMemo(() => messages
    .filter((message) => message.role === "step" || message.role === "error")
    .slice(-8)
    .reverse(), [messages]);
  const sessionTitleById = useMemo(
    () => Object.fromEntries(sessions.map((item) => [item.id, item.title])),
    [sessions],
  );
  const knownSessionIds = useMemo(
    () => new Set(sessions.map((item) => item.id)),
    [sessions],
  );
  const topGoals = collectGoalTitles(goalTree, 5);
  const shellStatus = useShellStatus({
    cockpitData, connectionStatus, continuity, agentVisual, isAgentBusy, ambientState, recentTrace, latestResponse,
    operatorStatus, activeSection, advancedWorkspaceOpen, sectionRefresh,
  });
  const {
    runtimeStatus, effectiveConnectionStatus, presenceMetadataUnavailable, presenceMetadataStale, connectionsDocked,
    connectionsDesktop, isConnectionsCurrent, desktopShellMeta, desktopContinuitySummary, seraphPresenceSnapshot,
    chatRuntimeIdentity, shellStatusItems, shellStatusSummary, seraphActivity, handleShellStatusAction,
  } = shellStatus;

  const artifactLineage = useArtifactLineage({ wfRuns });
  const entries = useOperatorEntries({
    cockpitData, wfRuns, approvals, savedRunbooks, continuity, sessionTitleById, recentTrace, artifacts,
    artifactLineage, sessionId,
  });
  const {
    operatorRunbooks, operatorMacros, operatorTriageEntries, operatorEvidenceEntries, operatorWorkflowEntries,
    primaryApprovalTriageEntry, primaryWorkflowTriageEntry, primaryEvidenceEntry, m7PrimaryWorkflow,
  } = entries;
  // Keep the existing operator-triage candidate visible, but require the
  // identity helper below to prove that it belongs to this goal before any
  // effectful control can be exposed.
  const artifactActions = useArtifactActions({
    wfRuns,
    artifacts,
    selectedInspector,
    setSelectedInspector,
    queueComposerDraft,
    queueArtifactWorkflowDraft,
    primaryEvidenceEntry,
    primaryWorkflowTriageEntry,
    artifactLineage,
  });

  const outcome = useOutcomeSummaries({
    m7PrimaryWorkflow, activeGoalsForCockpit, currentGoal, currentGoalLoop, latestGoalReceipt, goalTree, loadingGoals,
    goalLoopLoading, goalLoopError, cockpitData, wfRuns, approvals, shellStatus, latestArtifact, artifactLineage,
    operatorEvidenceEntries,
  });
  const {
    outcomeWorkflow, workflowLoadState, outcomeFailedStep, outcomeCheckpoint, outcomeApproval, approvalAuthorityReady,
    recoveryAuthorityReady, outcomeApprovalSummary, outcomeEvidence, outcomeGoal, outcomeResult, outcomeRoute,
    outcomeWork,
  } = outcome;
  const triage = useOperatorTriageActions({
    setSelectedInspector, wfRuns, approvals, artifactActions, studio, entries, focusPane, sessionId, knownSessionIds,
    openThread, queueThreadDraft, queueComposerDraft, paletteOpen, setPaletteOpen, windowsMenuOpen,
  });
  useExtensionStudioSelectionEffects(studio);

  // Rarely used shell controls live in one overflow menu (#1172). Shortcuts are
  // shown here and in tooltips instead of permanent hint chips.
  const moreMenuItems = useMoreMenuItems({
    activeSection,
    chatDockOpen,
    setChatDockOpen,
    newSession,
    onboardingCompleted,
    onSkipOnboarding,
    handleSkipOnboarding,
    setQuestPanelOpen,
    setPaletteOpen,
    studio,
    visiblePaneCount,
    setAdvancedWorkspaceOpen,
    setWindowsMenuOpen,
  });
  const coachPalette = useCoachPaletteRecords({ coachAvailable, paletteOpen, paletteQuery, attentionOwnerKey });


  function renderInspectorWindow() {
    return (
      <CockpitWorkspaceWindow
        panelId="inspector_pane"
        title="Selected item"
        meta={selectedInspector ? selectedInspector.kind : "nothing selected"}
        hint={COCKPIT_WINDOW_HINTS.inspector}
        showHint={cockpitHintsEnabled}
        minWidth={480}
        minHeight={240}
        onClose={() => closeWindowPane("inspector_pane")}
      >
        <section className="cockpit-panel cockpit-panel--embedded">
          <div className="cockpit-feed">
            <InspectorPane
              wfRuns={wfRuns}
              approvals={approvals}
              studio={studio}
              capActions={capActions}
              cockpitData={cockpitData}
              artifactActions={artifactActions}
              artifactLineage={artifactLineage}
              selectedInspector={selectedInspector}
              setSelectedInspector={setSelectedInspector}
              feedbackState={feedbackState}
              partialReceiptElement={partialReceiptElement}
              renderWorkflowCheckpointControls={renderWorkflowCheckpointControls}
              renderWorkflowRecoveryControls={renderWorkflowRecoveryControls}
              queueComposerDraft={queueComposerDraft}
              queueArtifactWorkflowDraft={queueArtifactWorkflowDraft}
              openThread={openThread}
              interventionsForWorkflow={interventionsForWorkflow}
              setSettingsPanelOpen={setSettingsPanelOpen}
            />
          </div>
        </section>
      </CockpitWorkspaceWindow>
    );
  }

  /**
   * In the Connections section (not the floating Windows workspace), each
   * panel below "What's connected" sits in a closed fold that mounts its
   * content on first open (#1368 slice 7). Windows mode is unchanged.
   */
  function foldInConnections(summary: string, content: ReactNode): ReactNode {
    if (!connectionsDocked) return content;
    return <Fold framed lazy summary={summary}>{content}</Fold>;
  }

  const deepLoad = useDeepLoadRenderers({ cockpitData });
  const { renderDeepLoadButton, renderDeepLoadState } = deepLoad;

  const operatorSurface = useOperatorSurfaceCallbacks({
    commands, triage, repair, deepPanes, deepLoad, wfRuns, cockpitData, approvals, studio, capActions, artifactActions,
    sessionId,
  });
  const {
    operatorSurfaceActions, operatorSurfaceApprovalActionDisabled, operatorSurfaceFailedWorkflowStep,
    operatorSurfaceRenderDeepLoadButton, operatorSurfaceRenderDeepLoadState,
    operatorSurfaceWorkflowBestContinuationRun, operatorSurfaceWorkflowCanContinue,
    operatorSurfaceWorkflowLatestBranchRun, operatorSurfaceWorkflowLatestFailureContext,
    operatorSurfaceWorkflowPrimaryOutputPath,
  } = operatorSurface;

  const { guardianStateActions } = useGuardianStateCallbacks({
    github, wfRuns, approvals, deepPanes, inspectGuardianInboxArtifact, openThread, selectCockpitSection,
  });
  const workflowTimeline = useWorkflowTimelineCallbacks({
    wfRuns, approvals, studio, artifactActions, capActions, cockpitData, openThread, repairWorkflowReplay,
    interventionsForWorkflow, recentInterventions, activeGoalsForCockpit, currentGoal, currentGoalLoop,
    latestGoalReceipt, sessionId,
  });
  const {
    workflowTimelineActions, workflowTimelineApprovalForWorkflow, workflowTimelineRecoveryAuthority,
    workflowTimelineInterventionsForWorkflow, workflowTimelineStudioEntryForWorkflowRun, workflowTimelineChildRuns,
    workflowTimelineSupervisionLabel, workflowTimelineSupervisionSummary, workflowTimelineStepFocusRecords,
    workflowTimelineBranchDebugSummary, workflowTimelineHistorySummary,
  } = workflowTimeline;

  // attentionOwner is rebuilt each render (its expiry check reads the clock); the pane
  // reads only these two fields, so key a stable copy on them.
  const attentionOwnerPrincipalId = attentionOwner?.principalId ?? null;
  const attentionOwnerSessionId = attentionOwner?.sessionId ?? null;
  const attentionOwnerPresent = Boolean(attentionOwner);
  const guardianAttentionOwner = useMemo(
    () => (attentionOwnerPresent ? { principalId: attentionOwnerPrincipalId as string, sessionId: attentionOwnerSessionId as string } : null),
    [attentionOwnerPresent, attentionOwnerPrincipalId, attentionOwnerSessionId],
  );

  return (
    <div className="cockpit-shell">
      <ChannelTaskReview handle={channelReviewHandle} ownerPrincipalId={cockpitData.operatorAuth.principalId}
        ownerSessionId={cockpitData.operatorAuth.sessionId}
        goalScope={JSON.stringify(activeGoalsForCockpit.map(goal => [goal.id, goal.revision, goal.owner_session_id, goal.status]))}
        onVerified={receipt => {
          setDiscardChannelReviewTaskId(null);
          channelReviewTaskRef.current = receipt.taskId;
          setFocusTaskId(receipt.taskId); selectCockpitSection("work");
        }}
        onDiscard={() => {
          const prior = channelReviewTaskRef.current;
          if (prior) {
            setDiscardChannelReviewTaskId(prior);
            setFocusTaskId(current => current === prior ? null : current);
          }
          channelReviewTaskRef.current = null;
        }} />
      <ChannelOutputReview handle={channelOutputHandle} ownerPrincipalId={cockpitData.operatorAuth.principalId}
        ownerSessionId={cockpitData.operatorAuth.sessionId}
        goalScope={JSON.stringify(activeGoalsForCockpit.map(goal => [goal.id, goal.revision, goal.owner_session_id, goal.status]))}
        onVerified={receipt => {
          setFocusTaskId(receipt.taskId); selectCockpitSection("work");
          inspectWorkBoardArtifact({ reference: receipt.reference, ownerSessionId: receipt.ownerSessionId,
            workflowRunId: receipt.workflowRunId, parentWorkflowRunId: null });
          channelOutputInspectionRef.current = { generation: workBoardInspectionGenerationRef.current, taskId: receipt.taskId };
        }}
        onDiscard={() => {
          const prior = channelOutputInspectionRef.current;
          if (prior && prior.generation === workBoardInspectionGenerationRef.current) {
            workBoardInspectionGenerationRef.current += 1;
            setSelectedInspector(null);
            setFocusTaskId(current => current === prior.taskId ? null : current);
          }
          channelOutputInspectionRef.current = null;
        }} />
      <header className="cockpit-topbar cockpit-shell-header">
        <div className="cockpit-brand">
          <span className="cockpit-brandmark">SERAPH</span>
          <span className="cockpit-brand-divider" aria-hidden="true">/</span>
          <span className="cockpit-brand-section">{COCKPIT_SECTION_LABELS[activeSection]}</span>
        </div>

        <div className="cockpit-shell-header-actions">
          {cockpitData.approvalLoadState === "ready" && cockpitData.pendingApprovals.length > 0 ? (
            <button
              type="button"
              className="cockpit-attention-pill"
              onClick={() => approvals.openApprovalsPane()}
              title="Review approvals that are blocking Seraph"
            >
              {pendingApprovalCountLabel(cockpitData.pendingApprovals.length)} approval{cockpitData.pendingApprovals.length === 1 ? "" : "s"} waiting
            </button>
          ) : null}
          <CockpitStatusMenu
            items={shellStatusItems}
            summary={shellStatusSummary}
            headline={chatRuntimeIdentity.model ?? chatRuntimeIdentity.label}
            onAction={handleShellStatusAction}
          />
          <button
            type="button"
            className="cockpit-shell-button"
            onClick={() => setPaletteOpen(true)}
            aria-label="Command palette"
            title="Command palette: capabilities, workflows and repair actions (Ctrl+K or ⌘K)"
          >
            <span className="cockpit-shell-button-label">Commands</span>
            <kbd className="cockpit-kbd" aria-hidden="true">⌘K</kbd>
          </button>
          <button
            type="button"
            className="cockpit-shell-button"
            onClick={() => setSettingsPanelOpen(true)}
            title="Settings (Shift+S)"
          >
            Settings
          </button>
          <CockpitMoreMenu items={moreMenuItems} />
        </div>

        <div className="cockpit-menu-anchor" ref={windowsMenuRef}>
            {windowsMenuOpen && (
              <WindowsMenuDrawer
                onClose={() => setWindowsMenuOpen(false)}
                visiblePaneCount={visiblePaneCount}
                activeLayoutId={activeLayoutId}
                onSelectLayout={handleSelectLayout}
                onResetWorkspace={handleResetWorkspace}
                onSaveWorkspace={handleSaveWorkspace}
                onShowAll={() => {
                  setAdvancedWorkspaceOpen(true);
                  showAllPanes();
                }}
                onHideNonCore={hideNonCorePanes}
                paneVisibility={paneVisibility}
                onTogglePane={togglePaneVisible}
                onFocusPane={focusPane}
              />
            )}
        </div>
      </header>

      <RuntimeOwnerBanner guardian={cockpitData.runtimeOwners.guardian} domains={cockpitData.runtimeOwners.domains} lifecycle={cockpitData.runtimeOwners.lifecycle} />

      <div className={`cockpit-main-stage ${chatDockOpen && activeSection !== "coach" ? "cockpit-main-stage--dock-open" : "cockpit-main-stage--dock-closed"}`}>
        <CockpitSectionNav
          activeSection={activeSection}
          coachAvailable={coachAvailable}
          onSelect={selectCockpitSection}
          attention={(
            <section className="cockpit-attention" aria-label="Needs you" data-testid="cockpit-attention">
              <h2 className="cockpit-attention-title">Needs you</h2>
              {cockpitData.approvalLoadState === "ready" ? (
                cockpitData.pendingApprovals.length > 0 ? (
                  <button type="button" className="cockpit-attention-row cockpit-attention-row--warning" onClick={() => approvals.openApprovalsPane()}>
                    <span className="cockpit-attention-count">{pendingApprovalCountLabel(cockpitData.pendingApprovals.length)}</span>
                    <span>approval{cockpitData.pendingApprovals.length === 1 ? "" : "s"} waiting</span>
                  </button>
                ) : (
                  <p className="cockpit-attention-row cockpit-attention-row--clear">No approvals waiting</p>
                )
              ) : (
                <button type="button" className="cockpit-attention-row" onClick={() => handleShellStatusAction({ kind: "refresh", label: "Check again" })}>
                  <span>{cockpitData.approvalLoadState === "loading" ? "Checking approvals…" : "Approvals not confirmed · check again"}</span>
                </button>
              )}
              {daemonPresence && daemonPresence.pending_notification_count > 0 ? (
                <button type="button" className="cockpit-attention-row" onClick={() => openSettingsSection("native")}>
                  <span className="cockpit-attention-count">{daemonPresence.pending_notification_count}</span>
                  <span>desktop notification{daemonPresence.pending_notification_count === 1 ? "" : "s"} queued</span>
                </button>
              ) : null}
              <button type="button" className="cockpit-attention-link" onClick={() => selectCockpitSection("home")}>
                Next steps, Inbox decisions and blocked work are on Home
              </button>
            </section>
          )}
        />
        <main className="cockpit-section-content" id="cockpit-main" tabIndex={-1}>
      {advancedWorkspaceOpen ? (
        <div className="cockpit-advanced-banner" role="status">
          <span>Workspace windows are open: drag pane headers to arrange them.</span>
          <button type="button" className="cockpit-shell-button cockpit-shell-button--compact" onClick={() => { setAdvancedWorkspaceOpen(false); setWindowsMenuOpen(false); }}>
            Close windows
          </button>
        </div>
      ) : null}
      {activeSection === "coach" && coachAvailable && attentionOwner && <CoachPane
        active ownerKey={attentionOwner.principalId} sessionKey={attentionOwnerKey!} timeZone={runtimeStatus?.timezone}
        recordId={coachPaletteRecord?.ownerKey === attentionOwnerKey ? coachPaletteRecord.id : undefined}
        key={coachPaletteRecord?.ownerKey === attentionOwnerKey ? coachPaletteRecord.selection : 0}
      />}
      {activeSection === "goals" ? <div className="cockpit-goals-host" ref={setGoalsInlineHost} /> : null}

      {currentHomeInspection && activeSection !== "home" ? <button type="button" onClick={() => selectCockpitSection("home")}>Return to Home snapshot</button> : null}
      <div hidden={activeSection !== "home"}>
        <CockpitHome
          active={activeSection === "home"}
          authenticated={Boolean(attentionOwner)}
          shellPendingApprovals={cockpitData.approvalLoadState === "ready" ? cockpitData.pendingApprovals.length : null}
          owner={attentionOwner}
          focusAttentionId={currentHomeInspection?.focusId ?? attentionNavigation.homeFocusId}
          onAttentionFocused={() => {
            // A focus request is used once; later Home re-reads must not move focus again (#1368).
            setHomeInspection(current => current && current.focusId !== null ? { ...current, focusId: null } : current);
            attentionNavigation.clearFocus();
          }}
          onOpenContinuation={(target, item, focusId) => {
            if (!attentionOwner || !attentionOwnerKey) return;
            setHomeInspection({ ownerKey: attentionOwnerKey, target, focusId });
            if (target.kind === "task" || target.kind === "output") {
              attentionNavigation.fromHome({ id: focusId, kind: "task", taskId: target.task_id, title: target.task_id, reason: "Inspect owning metadata", updatedAt: item.source_at, goalId: "goal_id" in item ? item.goal_id : null, threadId: null, recoveryAction: null, readOnly: item.ownership_access === "recovered_read_only", metadataConfirmed: true, priority: 0 });
              setFocusTaskId(target.task_id); selectCockpitSection("work");
            } else if (target.kind === "inbox") {
              setSelectedGuardianCandidate(null);
              attentionNavigation.focusInbox(target.inbox_id);
              selectCockpitSection("inbox");
            } else if (target.kind === "approval") approvals.openApprovalsPane(target.approval_id);
            else if (target.kind === "method") selectCockpitSection("library");
            else { selectCockpitSection("goals"); appEventBus.emit("attention:inspect-goal", { ...attentionOwner, goalId: target.goal_id, goalRevision: target.goal_revision, programmeId: target.kind === "programme" ? target.programme_id : null }); }
          }}
          onOpenAttention={(item) => {
            if (item.taskId && attentionNavigation.fromHome(item)) {
              setFocusTaskId(item.taskId);
              selectCockpitSection("work");
            } else if (item.inboxId) {
              setSelectedGuardianCandidate(null);
              attentionNavigation.focusInbox(item.inboxId);
              selectCockpitSection("inbox");
            }
          }}
          onOpenSection={selectCockpitSection}
          onOpenApprovals={approvals.openApprovalsPane}
          goalSummary={currentGoal ? {
            goalId: currentGoal.id,
            goalRevision: currentGoal.revision ?? 0,
            ownerSessionId: currentGoal.owner_session_id ?? "",
            title: currentGoal.title,
            status: currentGoal.status,
            criterion: currentGoalLoop?.goal.id===currentGoal.id && currentGoalLoop.goal.revision===currentGoal.revision
              ? currentGoalLoop.criterion?.description ?? null : currentGoal.success_criterion?.description ?? null,
          } : null}
          onOpenTask={(taskId) => {
            setFocusTaskId(taskId);
            selectCockpitSection("work");
          }}
        />
      </div>

      {activeSection === "reports" ? (
        <ReportsPanel
          key={attentionOwner ? `${attentionOwner.principalId}:${attentionOwner.sessionId}` : "unconfirmed"}
          active
          authenticated={Boolean(attentionOwner)}
        />
      ) : null}

      {activeSection === "inbox" ? (
        <section className="cockpit-section-surface cockpit-inbox-surface" data-testid="cockpit-inbox-section">
          <div className="cockpit-section-header">
            <div>
              <div className="cockpit-eyebrow">INBOX</div>
              <h2>Decisions</h2>
              <p>Things Seraph noticed that need a decision from you.</p>
            </div>
          </div>
          <div className="cockpit-inbox-layout">
            <GuardianInboxPanel
              key={attentionOwner ? `${attentionOwner.principalId}:${attentionOwner.sessionId}` : "unconfirmed"}
              ref={guardianInboxRef}
              currentOwnerPrincipalId={attentionOwner?.principalId ?? null}
              currentRootId={attentionOwner?.sessionId ?? null}
              active
              pageSize={20}
              pollIntervalMs={0}
              focusItemId={attentionNavigation.inboxFocusId}
              autoFocusAcceptedTask
              onSelectItem={setSelectedGuardianCandidate}
              selectedItemId={selectedGuardianCandidate?.id ?? null}
              onRefreshSelectedItem={refreshSelectedGuardianCandidate}
              onOpenTask={(taskId, item) => {
                attentionNavigation.fromInbox(taskId, item);
                setFocusTaskId(taskId);
                selectCockpitSection("work");
              }}
              onOpenGoals={() => selectCockpitSection("goals")}
              onOpenWork={() => selectCockpitSection("work")}
              onInspectArtifact={inspectGuardianInboxArtifact}
            />
            <GuardianCandidateInspector
              item={selectedGuardianCandidate}
              onClose={() => {
                const itemId = selectedGuardianCandidate?.id;
                setSelectedGuardianCandidate(null);
                if (itemId) window.setTimeout(() => {
                  const testId = `guardian-inbox-row-${itemId}`;
                  Array.from(document.querySelectorAll<HTMLElement>("[data-testid^=\"guardian-inbox-row-\"]"))
                    .find((row) => row.dataset.testid === testId)
                    ?.focus();
                }, 0);
              }}
              onOpenTask={(taskId) => {
                attentionNavigation.fromInbox(taskId, selectedGuardianCandidate);
                setFocusTaskId(taskId);
                selectCockpitSection("work");
              }}
              onInspectArtifact={inspectGuardianInboxArtifact}
            />
          </div>
        </section>
      ) : null}

      {activeSection === "library" ? (
        <>
          {currentHomeInspection?.target.kind === "method" && attentionOwner ? <HomeMethodInspection key={`${attentionOwnerKey}:${currentHomeInspection.target.proposal_id}`} target={currentHomeInspection.target} owner={attentionOwner} /> : null}
          <ProcedureV2Review
            active
            ownerPrincipalId={cockpitData.operatorAuth.principalId}
            ownerSessionId={cockpitData.operatorAuth.sessionId}
            selectedSourceTask={selectedProcedureSourceTask}
            goals={activeGoalsForCockpit}
            pendingApprovals={cockpitData.pendingApprovals.map((approval) => ({
              id: approval.id,
              status: approval.status,
              tool_name: approval.tool_name,
              summary: redactApprovalText(approval.summary, approval.approval_scope ?? approval.approval_context),
              expires_at: approval.expires_at,
            }))}
            onOpenApprovals={approvals.openApprovalsPane}
            onOpenTask={(taskId) => {
              setFocusTaskId(taskId);
              selectCockpitSection("work");
            }}
          />
          <CanonicalMemoryPanel
            active
            onOpenTask={(taskId) => {
              setFocusTaskId(taskId);
              selectCockpitSection("work");
            }}
            onOpenMemoryControls={() => {
              setAdvancedWorkspaceOpen(true);
              focusPane("operator_surface_pane");
              void loadGuardianMemory();
            }}
            onOpenCapabilities={() => {
              setLibraryCapabilitiesOpen(true);
              setPaneVisible("operator_surface_pane", true);
              focusPane("operator_surface_pane");
            }}
            onInspectLink={(link: CanonicalMemoryLink) => {
              const id = link.id;
              if (!id || !cockpitData.operatorAuth.sessionId) {
                setOperatorStatus("Memory evidence is unavailable because its owner-bound reference is incomplete.");
                return;
              }
              if (link.kind.includes("artifact")) {
                setLibraryInspectorOpen(true);
                inspectWorkBoardArtifact({
                  reference: { artifact_id: id },
                  ownerSessionId: cockpitData.operatorAuth.sessionId,
                  workflowRunId: null,
                  parentWorkflowRunId: null,
                });
                return;
              }
              setOperatorStatus(`Memory ${link.kind} ${id} is an opaque reference without an owner task link. It remains unavailable in this surface.`);
            }}
          />
        </>
      ) : null}

      {legacyWorkspaceVisible ? (
      <WorkspaceDockedContext.Provider value={!advancedWorkspaceOpen}>
      <div className={`cockpit-workspace ${advancedWorkspaceOpen ? "cockpit-workspace--floating" : "cockpit-workspace--docked"}`}>
        {visibleSections.rail && (
          <>
            {advancedWorkspaceOpen && paneVisibility.sessions_pane && (
              <CockpitWorkspaceWindow
                panelId="sessions_pane"
                title="Sessions"
                meta={activeSession ? activeSession.title : "fresh thread"}
                hint={COCKPIT_WINDOW_HINTS.sessions}
                showHint={cockpitHintsEnabled}
                minWidth={260}
                minHeight={180}
                onClose={() => closeWindowPane("sessions_pane")}
              >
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
              </CockpitWorkspaceWindow>
            )}

            {advancedWorkspaceOpen && paneVisibility.goals_pane && (
              <CockpitWorkspaceWindow
                panelId="goals_pane"
                title="Priorities"
                meta={loadingGoals ? "refreshing" : `${dashboard?.active_count ?? 0} active`}
                hint={COCKPIT_WINDOW_HINTS.goals}
                showHint={cockpitHintsEnabled}
                minWidth={280}
                minHeight={220}
                onClose={() => closeWindowPane("goals_pane")}
              >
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
              </CockpitWorkspaceWindow>
            )}

            {advancedWorkspaceOpen && paneVisibility.outputs_pane && (
              <CockpitWorkspaceWindow
                panelId="outputs_pane"
                title="Recent outputs"
                meta={`${artifacts.length} files`}
                hint={COCKPIT_WINDOW_HINTS.outputs}
                showHint={cockpitHintsEnabled}
                minWidth={280}
                minHeight={180}
                onClose={() => closeWindowPane("outputs_pane")}
              >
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
              </CockpitWorkspaceWindow>
            )}

            {advancedWorkspaceOpen && paneVisibility.approvals_pane && (
              <CockpitWorkspaceWindow
                panelId="approvals_pane"
                title="Pending approvals"
                meta={cockpitData.approvalLoadState === "loading"
                  ? "refreshing"
                  : cockpitData.approvalLoadState === "stale"
                    ? "unavailable"
                    : `${cockpitData.pendingApprovals.length} waiting`}
                hint={COCKPIT_WINDOW_HINTS.approvals}
                showHint={cockpitHintsEnabled}
                minWidth={300}
                minHeight={220}
                onClose={() => closeWindowPane("approvals_pane")}
              >
                <section className="cockpit-panel cockpit-panel--embedded">
                  <PendingApprovalsPane
                    approvals={cockpitData.pendingApprovals}
                    loadState={cockpitData.approvalLoadState}
                    pendingLifecycleApprovalId={approvals.pendingLifecycleApprovalId}
                    exactApprovalLoadState={approvals.exactApprovalLoadState}
                    selectedApprovalId={selectedInspector?.kind === "approval" ? selectedInspector.approval.id : null}
                    approvalStateById={approvals.approvalState}
                    onSelectApproval={(approval) => setSelectedInspector({ kind: "approval", approval })}
                    onQueueThreadDraft={queueThreadDraft}
                    onOpenThread={openThread}
                    approvalActionDisabled={approvals.approvalActionDisabled}
                    onApprovalDecision={approvals.handleApprovalDecision}
                  />
                </section>
              </CockpitWorkspaceWindow>
            )}
          </>
        )}

        {advancedWorkspaceOpen && paneVisibility.response_pane && (latestResponse || isAgentBusy) && (
          <CockpitWorkspaceWindow
            panelId="response_pane"
            title="Latest response"
            meta={
              latestResponse
                ? `${labelForRole(latestResponse)} · ${formatAge(latestResponse.timestamp)}`
                : "awaiting first reply"
            }
            hint="The newest assistant output stays pinned here while you keep the rest of the workspace visible."
            showHint={cockpitHintsEnabled}
            minWidth={420}
            minHeight={160}
            onClose={() => closeWindowPane("response_pane")}
          >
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
          </CockpitWorkspaceWindow>
        )}

        {visibleSections.guardianState && (
          <CockpitWorkspaceWindow
            panelId="guardian_state_pane"
            title="Guardian state"
            meta={
              operatorGuardianState
                ? `${operatorGuardianState.summary.overall_confidence} · ${operatorGuardianState.summary.action_posture.replace(/_/g, " ")}`
                : `${cockpitData.observerState?.time_of_day ?? "pending"} · ${cockpitData.observerState?.day_of_week ?? "today"}`
            }
            hint={COCKPIT_WINDOW_HINTS.guardianState}
            showHint={cockpitHintsEnabled}
            minWidth={420}
            minHeight={260}
            onClose={() => closeWindowPane("guardian_state_pane")}
          >
            <GuardianStatePane
              actions={guardianStateActions}
              setSelectedGuardianCandidate={setSelectedGuardianCandidate}
              refreshSelectedGuardianCandidate={refreshSelectedGuardianCandidate}
              renderDeepLoadButton={operatorSurfaceRenderDeepLoadButton}
              renderDeepLoadState={operatorSurfaceRenderDeepLoadState}
              setFocusTaskId={setFocusTaskId}
              setQuestPanelOpen={setQuestPanelOpen}
              setSelectedInspector={setSelectedInspector}
              activeSection={activeSection}
              advancedWorkspaceOpen={advancedWorkspaceOpen}
              approvalAuthorityReady={approvalAuthorityReady}
              approvalLoadState={cockpitData.approvalLoadState}
              attentionOwner={guardianAttentionOwner}
              attentionOwnerKey={attentionOwnerKey}
              capacityInspection={github.capacityInspection}
              capacityScope={github.capacityScope}
              githubConnectionLoaded={github.githubConnectionLoaded}
              githubConnectionReady={github.githubConnectionReady}
              githubFollowthrough={github.githubFollowthrough}
              latestArtifact={latestArtifact}
              observerState={cockpitData.observerState}
              operatorAuth={cockpitData.operatorAuth}
              operatorGuardianState={operatorGuardianState}
              operatorM8GuardianBrain={operatorM8GuardianBrain}
              outcomeApproval={outcomeApproval}
              outcomeApprovalSummary={outcomeApprovalSummary}
              outcomeCheckpoint={outcomeCheckpoint}
              outcomeEvidence={outcomeEvidence}
              outcomeFailedStep={outcomeFailedStep}
              outcomeGoal={outcomeGoal}
              outcomeResult={outcomeResult}
              outcomeRoute={outcomeRoute}
              outcomeWork={outcomeWork}
              outcomeWorkflow={outcomeWorkflow}
              recoveryAuthorityReady={recoveryAuthorityReady}
              selectedGuardianCandidate={selectedGuardianCandidate}
              workflowLoadState={workflowLoadState}
            />
          </CockpitWorkspaceWindow>
        )}

        {visibleSections.timeline && (
          <CockpitWorkspaceWindow
            panelId="operator_timeline_pane"
            title="Activity ledger"
            meta={`${visibleActivityGroups.length} groups · ${activitySummary?.llm_call_count ?? 0} llm`}
            hint={COCKPIT_WINDOW_HINTS.operatorTimeline}
            showHint={cockpitHintsEnabled}
            minWidth={360}
            minHeight={220}
            onClose={() => closeWindowPane("operator_timeline_pane")}
          >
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
          </CockpitWorkspaceWindow>
        )}

        {visibleSections.workBoard && (
          <CockpitWorkspaceWindow
            panelId="work_board_pane"
            title="Tasks"
            meta="your tasks"
            hint={COCKPIT_WINDOW_HINTS.workBoard}
            showHint={cockpitHintsEnabled}
            minWidth={640}
            minHeight={360}
            onClose={() => closeWindowPane("work_board_pane")}
          >
            {workBoardEvidenceStatus && (
              <div className="cockpit-sublist-item" role="status" aria-label={workBoardEvidenceStatus} aria-live="polite">
                {workBoardEvidenceStatus}
              </div>
            )}
            <WorkBoardPanel
              key={attentionOwner ? `${attentionOwner.principalId}:${attentionOwner.sessionId}` : "unconfirmed"}
              continuationOutput={currentHomeInspection?.target.kind === "output" ? currentHomeInspection.target : null}
              attentionContext={attentionNavigation.origin}
              onReturnAttention={() => {
                const section = attentionNavigation.returnContext();
                if (section) selectCockpitSection(section);
              }}
              onOpenAttentionGoal={() => {
                if (!attentionOwner || !attentionNavigation.origin?.goalId) return;
                selectCockpitSection("goals");
                appEventBus.emit("attention:inspect-goal", { ...attentionOwner, goalId: attentionNavigation.origin.goalId });
              }}
              onOpenAttentionThread={() => {
                if (!attentionOwner || !attentionNavigation.origin?.threadId) return;
                const ownerKey = attentionNavigation.origin.ownerKey;
                void openThread(attentionNavigation.origin.threadId).then((opened) => { if (opened && attentionNavigation.isCurrent(ownerKey)) selectCockpitSection("home"); });
              }}
              onOpenAccounting={() => {
                if (attentionOwner) appEventBus.emit("settings:inspect-accounting", attentionOwner);
              }}
              ownerPrincipalId={attentionOwner?.principalId ?? null}
              ownerSessionId={attentionOwner?.sessionId ?? null}
              focusTaskId={focusTaskId}
              discardFocusedTaskId={discardChannelReviewTaskId}
              onFocusTaskHandled={() => setFocusTaskId(null)}
              onSelectedTaskChange={setSelectedProcedureSourceTask}
              onOpenApprovals={() => focusPane("approvals_pane")}
              onOpenInboxCandidate={(item) => {
                setSelectedGuardianCandidate(item);
                selectCockpitSection("inbox");
              }}
              onInspectArtifact={inspectWorkBoardArtifact}
              onInspectPartialArtifact={inspectPartialArtifactReceipt}
              onInspectWorkflowRun={inspectWorkBoardWorkflowRun}
            />
          </CockpitWorkspaceWindow>
        )}

        {visibleSections.workflows && (
          <CockpitWorkspaceWindow
            panelId="workflows_pane"
            title="Workflow timeline"
            meta={`${wfRuns.workflowRunsWithArtifacts.length} recent`}
            hint={COCKPIT_WINDOW_HINTS.workflowTimeline}
            showHint={cockpitHintsEnabled}
            minWidth={380}
            minHeight={220}
            onClose={() => closeWindowPane("workflows_pane")}
          >
            <WorkflowTimelinePane
              actions={workflowTimelineActions}
              approvalActionDisabled={operatorSurfaceApprovalActionDisabled}
              approvalForWorkflow={workflowTimelineApprovalForWorkflow}
              failedWorkflowStep={operatorSurfaceFailedWorkflowStep}
              interventionsForWorkflow={workflowTimelineInterventionsForWorkflow}
              renderDeepLoadButton={operatorSurfaceRenderDeepLoadButton}
              renderDeepLoadState={operatorSurfaceRenderDeepLoadState}
              studioEntryForWorkflowRun={workflowTimelineStudioEntryForWorkflowRun}
              workflowBranchDebugSummary={workflowTimelineBranchDebugSummary}
              workflowChildRuns={workflowTimelineChildRuns}
              workflowHistorySummary={workflowTimelineHistorySummary}
              workflowLatestBranchRun={operatorSurfaceWorkflowLatestBranchRun}
              workflowRecoveryAuthority={workflowTimelineRecoveryAuthority}
              workflowStepFocusRecords={workflowTimelineStepFocusRecords}
              workflowSupervisionLabel={workflowTimelineSupervisionLabel}
              workflowSupervisionSummary={workflowTimelineSupervisionSummary}
              selectedInspector={selectedInspector}
              sessionTitleById={sessionTitleById}
              workflowRunsWithArtifacts={wfRuns.workflowRunsWithArtifacts}
            />
          </CockpitWorkspaceWindow>
        )}

        {visibleSections.interventions && (
          <CockpitWorkspaceWindow
            panelId="interventions_pane"
            title="Interventions"
            meta={`${recentInterventions.length} recent`}
            hint={COCKPIT_WINDOW_HINTS.interventions}
            showHint={cockpitHintsEnabled}
            minWidth={380}
            minHeight={220}
            onClose={() => closeWindowPane("interventions_pane")}
          >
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
          </CockpitWorkspaceWindow>
        )}

        {visibleSections.audit && (
          <CockpitWorkspaceWindow
            panelId="audit_pane"
            title="Audit surface"
            meta={`${cockpitData.auditEvents.length} events`}
            hint={COCKPIT_WINDOW_HINTS.audit}
            showHint={cockpitHintsEnabled}
            minWidth={340}
            minHeight={220}
            onClose={() => closeWindowPane("audit_pane")}
          >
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
          </CockpitWorkspaceWindow>
        )}

        {visibleSections.trace && (
          <CockpitWorkspaceWindow
            panelId="trace_pane"
            title="Live trace"
            meta={isAgentBusy ? "agent active" : "idle"}
            hint={COCKPIT_WINDOW_HINTS.trace}
            showHint={cockpitHintsEnabled}
            minWidth={320}
            minHeight={180}
            onClose={() => closeWindowPane("trace_pane")}
          >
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
          </CockpitWorkspaceWindow>
        )}

        {/* Connections opens on what's connected (#1368 slice 7); the rest is folded below it. */}
        {/* Not shown when signed out (the account endpoints would only answer 401). While the
            sign-in check runs, its place is held and nothing is read; a degraded check (5xx,
            network, timeout) still shows the list. */}
        {connectionsDocked && cockpitData.operatorAuth.status !== "unauthorized" && (
          <ConnectionsOverview
            waiting={cockpitData.operatorAuth.status === "loading"}
            desktop={connectionsDesktop}
            onRefresh={() => void loadPresenceContinuity(isConnectionsCurrent)}
          />
        )}

        {visibleSections.inspector && !connectionsDocked && renderInspectorWindow()}

        {activeSection === "connections" && cockpitData.operatorAuth.status === "authenticated" && foldInConnections(
          "Permissions: what Seraph is allowed to do",
          <EffectiveGrantsPanel key={cockpitData.operatorAuth.sessionId ?? "none"} sessionId={cockpitData.operatorAuth.sessionId} />,
        )}

        {visibleSections.conversation && (
          <>
            {(advancedWorkspaceOpen ? paneVisibility.presence_pane : activeSection === "connections") && foldInConnections(
              "Seraph's presence",
              <CockpitWorkspaceWindow
                panelId="presence_pane"
                title="Seraph presence"
                meta={effectiveConnectionStatus === "connected" ? "live link" : "direct fallback"}
                hint={COCKPIT_WINDOW_HINTS.presence}
                showHint={false}
                minWidth={368}
                minHeight={256}
                onClose={() => closeWindowPane("presence_pane")}
              >
                {({ isFront }) => <SeraphPresencePane snapshot={seraphPresenceSnapshot} isSelected={isFront} />}
              </CockpitWorkspaceWindow>,
            )}

            {advancedWorkspaceOpen && paneVisibility.conversation_pane && (
              <CockpitWorkspaceWindow
                panelId="conversation_pane"
                title="Conversation"
                meta={conversationWindowMeta(activeSession)}
                hint={COCKPIT_WINDOW_HINTS.conversation}
                showHint={cockpitHintsEnabled}
                minWidth={360}
                minHeight={260}
                onClose={() => closeWindowPane("conversation_pane")}
              >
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
              </CockpitWorkspaceWindow>
            )}

            {(advancedWorkspaceOpen ? paneVisibility.desktop_shell_pane : activeSection === "connections") && foldInConnections(
              "Desktop app and Telegram capture",
              <CockpitWorkspaceWindow
                panelId="desktop_shell_pane"
                title="Desktop shell"
                meta={desktopShellMeta}
                hint={COCKPIT_WINDOW_HINTS.desktopShell}
                showHint={cockpitHintsEnabled}
                minWidth={340}
                minHeight={220}
                onClose={() => closeWindowPane("desktop_shell_pane")}
              >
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
              </CockpitWorkspaceWindow>,
            )}

            {/* Nothing in docked Connections selects an item, so this only shows what was selected
                elsewhere; it stays a closed fold. The window inside keeps its "Selected item" title. */}
            {connectionsDocked && visibleSections.inspector && foldInConnections(
              "Last item you selected elsewhere",
              renderInspectorWindow(),
            )}

            {(advancedWorkspaceOpen ? paneVisibility.operator_surface_pane : activeSection === "library" && libraryCapabilitiesOpen) && (
              <CockpitWorkspaceWindow
                panelId="operator_surface_pane"
                title="Operator terminal"
                meta={`tool ${cockpitData.toolPolicyMode} · mcp ${cockpitData.mcpPolicyMode}`}
                hint={COCKPIT_WINDOW_HINTS.operatorTerminal}
                showHint={cockpitHintsEnabled}
                minWidth={360}
                minHeight={260}
                onClose={() => closeWindowPane("operator_surface_pane")}
              >
                <OperatorSurfacePane
                  surfaceState={operatorSurfaceState}
                  actions={operatorSurfaceActions}
                  approvalActionDisabled={operatorSurfaceApprovalActionDisabled}
                  failedWorkflowStep={operatorSurfaceFailedWorkflowStep}
                  renderDeepLoadButton={operatorSurfaceRenderDeepLoadButton}
                  renderDeepLoadState={operatorSurfaceRenderDeepLoadState}
                  workflowBestContinuationRun={operatorSurfaceWorkflowBestContinuationRun}
                  workflowCanContinue={operatorSurfaceWorkflowCanContinue}
                  workflowLatestBranchRun={operatorSurfaceWorkflowLatestBranchRun}
                  workflowLatestFailureContext={operatorSurfaceWorkflowLatestFailureContext}
                  workflowPrimaryOutputPath={operatorSurfaceWorkflowPrimaryOutputPath}
                  activitySummary={activitySummary}
                  approvalMode={cockpitData.approvalMode}
                  artifacts={artifacts}
                  auditEvents={cockpitData.auditEvents}
                  browserJournal={cockpitData.browserJournal}
                  browserProviders={cockpitData.browserProviders}
                  browserSessions={cockpitData.browserSessions}
                  capabilityPackReadback={cockpitData.capabilityPackReadback}
                  capabilityPackReadbackError={cockpitData.capabilityPackReadbackError}
                  capabilityRecommendations={cockpitData.capabilityRecommendations}
                  catalogItems={cockpitData.catalogItems}
                  continuityPresenceSurfaces={continuityPresenceSurfaces}
                  doctorPlans={doctorPlans}
                  extensionPackages={cockpitData.extensionPackages}
                  guardianMemoryLiveControl={guardianMemoryLiveControl}
                  knownSessionIds={knownSessionIds}
                  m7PrimaryWorkflow={m7PrimaryWorkflow}
                  marketplaceFlows={cockpitData.marketplaceFlows}
                  mcpPolicyMode={cockpitData.mcpPolicyMode}
                  mcpServers={cockpitData.mcpServers}
                  operatorBenchmarkProof={operatorBenchmarkProof}
                  operatorEvidenceEntries={operatorEvidenceEntries}
                  operatorMacros={operatorMacros}
                  operatorRunbooks={operatorRunbooks}
                  operatorStatus={operatorStatus}
                  operatorTriageEntries={operatorTriageEntries}
                  operatorWorkflowEntries={operatorWorkflowEntries}
                  pendingApprovals={cockpitData.pendingApprovals}
                  primaryApprovalTriageEntry={primaryApprovalTriageEntry}
                  primaryEvidenceEntry={primaryEvidenceEntry}
                  primaryWorkflowTriageEntry={primaryWorkflowTriageEntry}
                  runtimeReceipt={cockpitData.runtimeReceipt}
                  savedRunbooks={savedRunbooks}
                  setOperatorStatus={setOperatorStatus}
                  setPaletteOpen={setPaletteOpen}
                  setRuntimeReceipt={cockpitData.setRuntimeReceipt}
                  setSavedRunbooks={setSavedRunbooks}
                  setSelectedInspector={setSelectedInspector}
                  setStudioOpen={studio.setStudioOpen}
                  setStudioSelectedId={studio.setStudioSelectedId}
                  skills={cockpitData.skills}
                  starterPacks={cockpitData.starterPacks}
                  studioEntries={studio.studioEntries}
                  toolPolicyMode={cockpitData.toolPolicyMode}
                  tools={cockpitData.tools}
                  workflowRunByIdentity={wfRuns.workflowRunByIdentity}
                  workflowRunsWithArtifacts={wfRuns.workflowRunsWithArtifacts}
                  workflows={cockpitData.workflows}
                />
              </CockpitWorkspaceWindow>
            )}
          </>
        )}
      </div>
      </WorkspaceDockedContext.Provider>
      ) : null}
        </main>
        {activeSection !== "coach" && <CockpitConversationDock
          open={chatDockOpen}
          onToggle={() => setChatDockOpen(!chatDockOpen)}
          sessionTitle={activeSession?.title ?? "New chat"}
          sessions={sessions}
          currentSessionId={sessionId}
          onSwitchSession={(id) => {
            clearSessionContinuity(id);
            switchSession(id, "live");
          }}
          onNewSession={() => newSession()}
          messages={conversationMessages}
          isAgentBusy={isAgentBusy}
          activity={seraphActivity}
          roleLabel={labelForRole}
          ageLabel={formatAge}
          onOpenApprovals={approvals.openApprovalsPane}
          onboarding={
            <OnboardingDock
              onboardingCompleted={onboardingCompleted}
              canSkipOnboarding={Boolean(onSkipOnboarding)}
              noticeDismissed={onboardingNoticeDismissed}
              actionStatus={onboardingActionStatus}
              onSkip={handleSkipOnboarding}
              onDismissNotice={() => setOnboardingNoticeDismissed(true)}
            />
          }
          composerValue={composer}
          onComposerChange={setComposer}
          onSubmit={handleSubmit}
          inputRef={inputRef}
          placeholder={
            effectiveConnectionStatus === "connected"
              ? "Message Seraph…"
              : "Live link offline: messages use the direct chat fallback."
          }
          submitDisabled={submitDisabled}
        />}
      </div>

      {studio.studioOpen && (
        <ExtensionStudioOverlay
          studio={studio}
          extensionPackages={cockpitData.extensionPackages}
          queueComposerDraft={queueComposerDraft}
          runCapabilityActions={capActions.runCapabilityActions}
        />
      )}
      {paletteOpen && (
        <CommandPalette
          onClose={() => setPaletteOpen(false)}
          query={paletteQuery}
          onQueryChange={setPaletteQuery}
          capabilityRecommendations={cockpitData.capabilityRecommendations}
          operatorRunbooks={operatorRunbooks}
          operatorMacros={operatorMacros}
          starterPacks={cockpitData.starterPacks}
          workflows={cockpitData.workflows}
          skills={cockpitData.skills}
          mcpServers={cockpitData.mcpServers}
          tools={cockpitData.tools}
          catalogItems={cockpitData.catalogItems}
          executeRunbook={executeRunbook}
          queueComposerDraft={queueComposerDraft}
          runCapabilityAction={capActions.runCapabilityAction}
          coachRecords={coachPalette.value}
          onOpenCoachRecord={(recordId) => {
            if (!coach.selectCoachRecord(recordId)) return;
            selectCockpitSection("coach");
            setPaletteOpen(false);
          }}
        />
      )}


    </div>
  );
}
