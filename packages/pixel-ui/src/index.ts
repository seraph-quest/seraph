export * from "./types";
export * from "./runtime/hostBridge";
export * from "./components/primitives";
export {
  SanctumView,
  deriveCompanionState,
  isCompanionVoiceActive,
  isNonRetryableVoiceError,
  type SanctumViewProps,
} from "./views/SanctumView";
export { QuestLogView, QuestLogTab, type QuestLogViewProps } from "./views/QuestLogView";
export { CodexView, type CodexViewProps } from "./views/CodexView";
export { ArmoryView, SystemSubTab, normalizeMcpServers, type ArmoryViewProps } from "./views/ArmoryView";
export { FloatingHudView, type FloatingHudViewProps } from "./views/FloatingHudView";
export {
  SeraphPixelApp,
  deriveCompanionActivityLabel,
  type SeraphPixelAppProps,
} from "./views/SeraphPixelApp";
export {
  SystemMapCanvas,
  SystemMapVariant,
  type SystemMapCanvasProps,
} from "./components/SystemMapCanvas";
export {
  SystemNodeKind,
  SystemNodeStatus,
  buildRuntimeTelemetryProjection,
  type DeviceMeshNodeLike,
  type McpServerStatusLike,
  type ConnectorConnectionLike,
  type ConnectorSummaryLike,
  type BrowserLaneStatusLike,
  type DesktopLaneStatusLike,
  type SystemTelemetryNode,
  type SystemTelemetryEdge,
  type RuntimeTelemetryInput,
  type RuntimeTelemetryProjection,
} from "./runtime/telemetryProjection";
export {
  SettingsDrawer,
  normalizeSettingsDrawerTab,
  resolveKnownSettingsDrawerTab,
  type SettingsDrawerProps,
} from "./components/SettingsDrawer";
export {
  ModelConfigSection,
  ModelProviderTab,
  type ModelConfigSectionProps,
} from "./components/ModelConfigSection";
export {
  AccountRecoverySection,
  type AccountRecoverySectionProps,
} from "./components/AccountRecoverySection";
export {
  DevicePairingCards,
  type DevicePairingCardsProps,
} from "./components/DevicePairingCards";
export {
  CheckupPanel,
  type CheckupPanelProps,
} from "./components/CheckupPanel";
export {
  DeviceMeshGrid,
  type DeviceMeshGridProps,
} from "./components/DeviceMeshGrid";
export {
  AddCapabilityWizard,
  CAPABILITY_TEMPLATES,
  CapabilityTemplateId,
  type AddCapabilityWizardProps,
  type CapabilityTemplateSpec,
} from "./components/AddCapabilityWizard";
export {
  SetupWizardModal,
  type SetupWizardModalProps,
} from "./components/SetupWizardModal";
export {
  CoachConsoleModal,
  type CoachConsoleModalProps,
} from "./components/CoachConsoleModal";
export {
  ArtifactsDeskTab,
  type ArtifactsDeskTabProps,
} from "./components/ArtifactsDeskTab";
export {
  EntityWikiTab,
  type EntityWikiTabProps,
} from "./components/EntityWikiTab";
export {
  KnowledgeGraphCanvas,
  type KnowledgeGraphCanvasProps,
} from "./components/KnowledgeGraphCanvas";
export {
  ContextInspectorPanel,
  ContextNodeKind,
  ContextBlockKind,
  type ContextInspectorPanelProps,
  type ContextGraphNodeItem,
  type FoldedSpanItem,
  type ContextTurnBlockItem,
  type SessionContextStatePayload,
  type UnfoldedSpanTurnItem,
  type UnfoldedContextSpanPayload,
} from "./components/ContextInspectorPanel";
export {
  SkillDiffReviewer,
  type SkillDiffReviewerProps,
} from "./components/SkillDiffReviewer";
export {
  TodayStrip,
  type TodayStripProps,
} from "./components/TodayStrip";
export {
  DedicatedBrowserProfileCard,
  type DedicatedBrowserProfileCardProps,
} from "./components/DedicatedBrowserProfileCard";
export {
  encodeQrMatrix,
  encodePairingUrl,
  decodePairingUrlBase64,
  QrCodeSvg,
  type QrPairingPayload,
  type QrCodeSvgProps,
} from "./lib/qrSvg";
export {
  WorkBoardNewTaskMenu,
  type WorkBoardGoalOption,
  type WorkBoardNewTaskMenuProps,
} from "./components/WorkBoardNewTaskMenu";
export {
  WorkBoardTaskInspector,
  type WorkBoardTaskInspectorProps,
} from "./components/WorkBoardTaskInspector";
export {
  SpecialistTeamPanel,
  type SpecialistTeamPanelProps,
  type SpecialistTeamRoster,
} from "./components/SpecialistTeamPanel";
export {
  DesktopControlLaneCard,
  InputLaneState,
  type DesktopControlLaneCardProps,
  type DesktopControlStatusPayload,
  type DesktopGrantScopeItem,
  type DesktopLedgerEntryItem,
} from "./components/DesktopControlLaneCard";
export {
  ActionApprovalCard,
  SessionLowRiskOptIn,
  formatTruncatedDigest,
  isLowRiskGrantActionEligible,
  isLowRiskGrantEligible,
  type ActionApprovalCardProps,
  type SessionLowRiskOptInProps,
} from "./components/ActionApprovalCard";
export {
  DockablePanel,
  DockAnchor,
  DOCK_PANEL_STORAGE_KEY,
  defaultDockLayout,
  clampDockLayout,
  loadDockLayout,
  saveDockLayout,
  type DockPanelLayout,
  type DockablePanelProps,
} from "./components/DockablePanel";
export {
  LocalModelPackCard,
  LocalPackStatus,
  ManifestPinStatus,
  type LocalModelPackCardProps,
  type LocalModelPackItem,
  type LocalOnnxBundleItem,
  type LocalPacksInventoryPayload,
} from "./components/LocalModelPackCard";
export {
  SchemaConfigForm,
  STORED_SECRET_SENTINEL,
  type SchemaConfigFormProps,
} from "./components/SchemaConfigForm";
export {
  CommandSearchModal,
  type CommandSearchModalProps,
} from "./components/CommandSearchModal";
export {
  ExtensionsTab,
  type ExtensionsTabProps,
} from "./components/ExtensionsTab";
export {
  ProactiveReadinessCard,
  ProactiveReadinessState,
  parseProactiveReadinessPayload,
  type ProactiveReadinessCardProps,
  type ProactiveResearchReadiness,
  type PairedEdgeNodesReadiness,
  type BrowserCompanionPackReadiness,
  type ConnectorReadinessItem,
  type ProactiveDailyLoopReadiness,
} from "./components/ProactiveReadinessCard";
export {
  ResearchRoutinesPanel,
  ResearchSourceStatus,
  DossierActionCardKind,
  DossierActionCardRiskTier,
  MarkdownBlockKind,
  parseSafeMarkdownBlocks,
  renderSafeInlineMarkdown,
  type ResearchRoutinesPanelProps,
  type SignalBlueprintTemplate,
  type SignalBlueprintInstance,
  type DailyResearchDossierItem,
  type DossierActionCardItem,
  type SourceCollectionReceiptItem,
} from "./components/ResearchRoutinesPanel";
export * from "./lib/voiceCatalog";
export * from "./lib/humanErrors";
