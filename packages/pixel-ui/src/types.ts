export enum RpgView {
  Sanctum = "sanctum",
  QuestLog = "quest_log",
  Codex = "codex",
  Armory = "armory",
}

export enum CockpitOverlayMode {
  Zen = "zen",
  Companion = "companion",
  DeepWork = "deep_work",
}

export enum CompanionState {
  Idle = "idle",
  Listening = "listening",
  Thinking = "thinking",
  Speaking = "speaking",
  Alert = "alert",
}

export enum FrameVariant {
  Primary = "primary",
  Recessed = "recessed",
  Gold = "gold",
  Alert = "alert",
  Hud = "hud",
}

export enum ButtonVariant {
  Primary = "primary",
  Secondary = "secondary",
  Danger = "danger",
  Ghost = "ghost",
}

export enum BadgeTone {
  Ready = "ready",
  Working = "working",
  NeedsYou = "needs_you",
  Blocked = "blocked",
  Off = "off",
}

export enum PixelIconName {
  Sanctum = "sanctum",
  QuestLog = "quest_log",
  Codex = "codex",
  Armory = "armory",
  Mic = "mic",
  MicOff = "mic_off",
  Speaker = "speaker",
  SpeakerOff = "speaker_off",
  Send = "send",
  Stop = "stop",
  Expand = "expand",
  Settings = "settings",
  Plug = "plug",
  Spark = "spark",
  Shield = "shield",
  Refresh = "refresh",
  Plus = "plus",
  Check = "check",
  Close = "close",
  Alert = "alert",
  Keyboard = "keyboard",
}

export enum SttBackendMode {
  WhisperKitAne = "whisperkit_ane",
  AppleSpeechOnDevice = "apple_speech_on_device",
  JupyterRemoteWs = "jupyter_remote_ws",
}

export enum TalkKeyPreset {
  OptionSpace = "Option+Space",
  OptionS = "Option+S",
  OptionD = "Option+D",
  CtrlSpace = "Ctrl+Space",
  CmdShiftSpace = "Cmd+Shift+Space",
  F5 = "F5",
}

export enum GoalLevel {
  Vision = "vision",
  Annual = "annual",
  Quarterly = "quarterly",
  Monthly = "monthly",
  Weekly = "weekly",
  Daily = "daily",
}

export enum GoalDomain {
  Productivity = "productivity",
  Performance = "performance",
  Health = "health",
  Influence = "influence",
  Growth = "growth",
}

export enum ThemeMode {
  Night = "dark",
  Paper = "light",
  System = "system",
}

export enum HostPlatform {
  Web = "web",
  TauriMacos = "tauri-macos",
  TauriLinux = "tauri-linux",
  TauriIos = "tauri-ios",
}

export enum VpnConnectivityState {
  Connected = "connected",
  TailscaleOffline = "tailscale_offline",
  SidestoreRefreshSuspected = "sidestore_refresh_suspected",
  HostUnreachable = "host_unreachable",
}

export interface VpnConnectivityStatus {
  state: VpnConnectivityState;
  tailscale_interface_up: boolean;
  other_vpn_active: boolean;
  backend_reachable: boolean;
  detail: string;
}

export interface MobilePairingSummary {
  configured: boolean;
  origin: string | null;
  pairing_id_prefix: string | null;
}

export enum AudioOwnership {
  Native = "native",
  WebFallback = "web-fallback",
}

export enum MessageKind {
  User = "user",
  Agent = "agent",
  Tool = "tool",
  Status = "status",
  Proactive = "proactive",
  Approval = "approval",
  Clarification = "clarification",
  Error = "error",
}

export interface ToolStreamCard {
  id: string;
  toolName: string;
  summary: string;
  stepNumber?: number;
  status: "running" | "done" | "error";
}

export enum WriteRiskTier {
  LowRiskReversible = "low_risk_reversible",
  ExternalMutation = "external_mutation",
  Destructive = "destructive",
}

export enum GrantScope {
  ExactPayloadOnce = "exact_payload_once",
  SessionLowRisk = "session_low_risk",
}

export enum LowRiskActionKind {
  LocalUnsentDraft = "local_unsent_draft",
  BoundedLocalNoteAppend = "bounded_local_note_append",
}

export interface SessionLowRiskGrantMetadata {
  grant_id: string;
  grant_scope: GrantScope;
  risk_tier: WriteRiskTier;
  owner_principal_id: string;
  operator_session_id: string;
  allowed_actions: LowRiskActionKind[];
  note_vault_root: string | null;
  max_append_bytes: number;
  granted_at: string;
}

export interface SessionLowRiskGrantStatus {
  active: boolean;
  grant: SessionLowRiskGrantMetadata | null;
}

export interface ActionApprovalDecisionOptions {
  activateSessionGrant?: boolean;
  allowedActions?: LowRiskActionKind[];
  noteVaultRoot?: string;
}

export interface ActionApprovalCardPayload {
  card_id: string;
  connector_id: string;
  action_kind: string;
  risk_tier: WriteRiskTier;
  grant_scope: GrantScope;
  recipient_summary: string;
  subject_or_target: string;
  payload_preview: string;
  payload_digest: string;
  approval_id: string;
  job_id: string;
  readback_supported: boolean;
  reversible: boolean;
}

export enum StreamVerificationState {
  UnverifiedStream = "unverified_stream",
  ReceiptVerified = "receipt_verified",
  ReceiptFailed = "receipt_failed",
}

export interface PixelMessage {
  id: string;
  kind: MessageKind;
  content: string;
  timestamp: number;
  sessionId?: string | null;
  toolCard?: ToolStreamCard;
  toolName?: string;
  approvalId?: string;
  actionApprovalCard?: ActionApprovalCardPayload;
  riskLevel?: string;
  riskTier?: WriteRiskTier;
  actionKind?: string;
  requiredPermissions?: string[];
  payloadDigest?: string | null;
  expectedPayloadDigest?: string | null;
  requireExactPayloadDigest?: boolean;
  verificationState?: StreamVerificationState | null;
  question?: string;
  reason?: string | null;
  options?: string[];
  turnId?: string | null;
  step?: number;
  category?: string;
  code?: string;
  recoveryAction?: string;
  settingsSection?: string;
}

export interface PendingApprovalItem {
  id: string;
  tool_name: string;
  risk_level: string;
  summary?: string | null;
  session_id?: string | null;
  required_permissions?: string[];
  risk_tier?: WriteRiskTier;
  grant_scope?: GrantScope;
  action_kind?: string;
  payload_digest?: string | null;
  expected_payload_digest?: string | null;
  require_exact_payload_digest?: boolean;
  action_approval_card?: ActionApprovalCardPayload | null;
}

export interface SessionSummary {
  id: string;
  title: string;
  updated_at: string;
  last_message: string | null;
}

export interface GoalNode {
  id: string;
  title: string;
  level: string;
  domain: string;
  status: string;
  progress?: number;
  revision?: number;
  children?: GoalNode[];
}

export interface GoalDashboardStats {
  active_count?: number;
  completed_count?: number;
  by_domain?: Record<string, number>;
}

export interface GuardianOpportunity {
  id: string;
  title?: string;
  summary?: string;
  status: string;
  goal_id?: string | null;
  revision?: number;
  goal_revision?: number;
  created_at?: string;
}

export type CoachExercise =
  | "morning"
  | "evening"
  | "reflect"
  | "review"
  | "weekly"
  | "capture"
  | "decide"
  | "principle"
  | "diagnose"
  | "quiet_room"
  | "rehearse"
  | "acted_as"
  | "win"
  | "dry_run"
  | "self_image"
  | "pause"
  | "forgive"
  | "happiness";

export interface CoachRhythmRule {
  per: "day" | "week" | "off";
  times?: number | null;
}

export interface CoachRhythmSnapshot {
  rules: Partial<Record<CoachExercise, CoachRhythmRule>>;
  rest_days: number[];
  started?: string | null;
  since: Partial<Record<CoachExercise, string>>;
}

export interface CoachMorningFocus {
  record_id: string;
  kind: "principle" | "self_image";
  title: string;
}

export interface CoachConversationStatus {
  available: boolean;
  reason: string | null;
  privacy: "own_server" | "unverified";
}

export interface CoachThreadSummary {
  id: string;
  title: string;
  created_at: number;
  updated_at: number;
  mode: string | null;
  about_record: string | null;
}

export interface CoachTurnInput {
  thread_id: string;
  message_id: string;
  expected_revision: number;
  text: string;
}

export interface CoachTurnResult {
  thread_id: string;
  message_id: string;
  revision: number;
  mode: string;
  reply: string;
  record_id?: string | null;
}

export interface MemoryRecordItem {
  id: string;
  kind: string;
  summary?: string | null;
  content?: string;
  status: string;
  confidence?: number;
  importance?: number;
  pinned?: boolean;
  is_pinned?: boolean;
  updated_at?: string;
}

export enum DreamingSuggestionDisposition {
  Pending = "pending",
  Drafted = "drafted",
  Dismissed = "dismissed",
}

export enum DreamingSuggestionAction {
  Draft = "draft",
  Dismiss = "dismiss",
}

export interface DreamingCapabilitySuggestion {
  target_type: string;
  objective: string;
  rationale: string;
  suggestion_digest: string;
  disposition: DreamingSuggestionDisposition;
  proposal_id?: string | null;
  draft_handle?: string | null;
}

export interface DreamingStatusSnapshot {
  has_run: boolean;
  episode_id: string | null;
  last_run_at: string | null;
  summary: string | null;
  sources: Record<string, number>;
  stored_count: number;
  created_count: number;
  merged_count: number;
  capability_suggestions: DreamingCapabilitySuggestion[];
  screen_evidence_included?: boolean;
  github_evidence_included?: boolean;
}

export interface MemoryAuditReceiptItem {
  id?: string;
  event_type: string;
  summary?: string;
  created_at?: string;
  timestamp?: string;
  actor?: string;
}

export interface TaskMemoryProposalItem {
  proposal_id: string;
  schema_version?: string;
  status: string;
  memory_kind?: string | null;
  preview_text?: string | null;
  reason_code?: string | null;
  preferred_capability_id?: string | null;
  created_at?: string | null;
}

export enum CommunicationTonePreset {
  CalmDirect = "calm_direct",
  WarmCoach = "warm_coach",
  LightRpgCompanion = "light_rpg_companion",
}

export enum StarterPackAvailability {
  Ready = "ready",
  Partial = "partial",
  Blocked = "blocked",
}

export enum StarterPackInstallItemType {
  Skill = "skill",
  McpServer = "mcp_server",
}

export interface UserProfileSnapshot {
  name?: string | null;
  onboarding_completed?: boolean;
  soul_sections?: Record<string, string>;
  soul_text?: string;
  soul_revision?: string | null;
  communication_tone_preset?: CommunicationTonePreset | null;
}

export interface StarterPackInstallItemStatus {
  name: string;
  type: StarterPackInstallItemType;
  installed: boolean;
  availability: string;
  blocked_reason?: string | null;
}

export interface StarterPackBlockedEntry {
  name: string;
  availability?: string;
  missing_tools?: string[];
  missing_skills?: string[];
}

export interface StarterPackItem {
  name: string;
  label: string;
  description: string;
  sample_prompt?: string;
  skills: string[];
  workflows: string[];
  install_items: string[];
  ready_skills?: string[];
  ready_workflows?: string[];
  ready_install_items?: string[];
  missing_install_items?: string[];
  install_item_statuses?: StarterPackInstallItemStatus[];
  blocked_skills?: StarterPackBlockedEntry[];
  blocked_workflows?: StarterPackBlockedEntry[];
  availability: StarterPackAvailability;
}

export interface MemoryProviderSummaryItem {
  name: string;
  provider_kind: string;
  runtime_state?: string;
  capabilities?: string[];
  configured?: boolean;
}

export interface FactProposalItem {
  id: string;
  entity_name?: string;
  predicate: string;
  value_text: string;
  revision: number;
  preview_digest: string;
  status: string;
}

export interface CoachJournalItem {
  record: {
    id: string;
    type: string;
    title: string;
    status: string;
    updated_at?: number;
  };
}

export interface EndOfDayReportItem {
  episode_id: string;
  title?: string;
  date?: string;
  report_date?: string;
  created_at?: string;
  body?: string;
  summary?: Record<string, unknown>;
}

export interface McpServerStatus {
  url?: string;
  description?: string;
  enabled: boolean;
  connected?: boolean;
  tool_count?: number;
  managed_by_mcp_host?: boolean;
}

export enum McpHostSyncState {
  Disabled = "disabled",
  SeamClosed = "seam_closed",
  Connected = "connected",
  Reconnecting = "reconnecting",
  Degraded = "degraded",
}

export interface McpHostSyncStatus {
  state: McpHostSyncState | string;
  configured: boolean;
  deferred?: boolean;
  synced_server_count?: number;
  failures?: number;
  error?: string | null;
  last_sync_at?: number | null;
}

export interface PluginsConfigServerEntry {
  enabled?: boolean;
  location?: string;
  transport?: string;
  description?: string | null;
  url?: string | null;
  command?: string | null;
  cwd?: string | null;
  args?: string[];
  headers?: Record<string, string>;
  env?: Record<string, string>;
  timeout_secs?: number;
  max_output_bytes?: number;
  allow_loopback_edge?: boolean;
  memory_provider?: Record<string, unknown> | null;
}

export interface PluginsConfigStatus {
  exists: boolean;
  path?: string;
  revision?: string;
  sync_status?: McpHostSyncStatus;
  config?: {
    version?: number;
    plugins?: Array<{
      name: string;
      location?: string;
      enabled?: boolean;
      transport?: string;
    }>;
    mcp_servers?: Record<string, PluginsConfigServerEntry>;
    skills?: { dirs?: string[] };
    site_policy?: Record<string, unknown>;
  } | null;
}

export interface PluginsConfigValidationResult {
  valid: boolean;
  issues: string[];
  warnings: string[];
  config?: PluginsConfigStatus["config"];
}

export interface SkillSummary {
  name: string;
  description?: string;
  enabled: boolean;
  file_path?: string;
  requires_tools?: string[];
  permission_status?: string;
  missing_manifest_tools?: string[];
}

export interface SkillDiagnosticsPayload {
  skills: SkillSummary[];
  load_errors: Array<{ file_path?: string; message: string; phase?: string }>;
  loaded_count: number;
  error_count: number;
}

export type SkillErrorItem = string | { file_path?: string; message?: string };

export interface SkillSourcePayload {
  name: string;
  file_path: string;
  content: string;
  valid: boolean;
  errors: SkillErrorItem[];
  runtime_ready?: boolean;
  missing_tools?: string[];
}

export interface SkillValidationResult {
  valid: boolean;
  errors: SkillErrorItem[];
  runtime_ready?: boolean;
  missing_tools?: string[];
  skill?: { name?: string; description?: string };
}

export interface EdgeRuntimeStatus {
  platform: HostPlatform;
  audioOwnership: AudioOwnership;
  sttMode: SttBackendMode;
  whisperkitAvailable: boolean;
  appleSpeechAvailable: boolean;
  edgePaired: boolean;
  edgeDaemonEnabled?: boolean;
  edgeDaemonRunning: boolean;
  mcpBridgeRunning: boolean;
  backendOrigin: string;
  hotkey: string;
  lastHudPopMs: number | null;
  ttsVoice?: string;
  ttsSpeed?: number;
  voiceLanguage?: string;
  setupCompleted?: boolean;
  hasOperatorSession?: boolean;
  hotkeyRegistered?: boolean;
  hotkeyError?: string | null;
  micPermission?: PermissionState | string;
  speechPermission?: PermissionState | string;
}

export interface HudConfig {
  hotkey: string;
  sttMode: SttBackendMode;
  autoSpeak: boolean;
  backendOrigin: string;
  ttsVoice?: string;
  ttsSpeed?: number;
  voiceLanguage?: string;
  edgeDaemonEnabled?: boolean;
  setupCompleted?: boolean;
}

export enum AttentionSourceKind {
  GuardianInbox = "guardian_inbox",
  ProgrammeDigest = "programme_digest",
  GuardianOpportunity = "guardian_opportunity",
  CoachCheckin = "coach_checkin",
}

export enum GuardianInboxActionKind {
  AcceptFollowup = "accept_followup",
  Snooze = "snooze",
  Dismiss = "dismiss",
}

export enum CheckinFinishOutcome {
  Sent = "sent",
  Ambiguous = "ambiguous",
  NotStarted = "not_started",
}

export interface AttentionItem {
  id: string;
  source_kind: AttentionSourceKind;
  title: string;
  summary: string;
  state: string;
  revision: number;
  created_at?: string | null;
  updated_at?: string | null;
  available_actions: string[];
  kind?: string;
  day?: string;
}

export interface AttentionProjection {
  items: AttentionItem[];
  unread_count: number;
  counts_by_source: Record<string, number>;
  degraded_sources: string[];
}

export interface CheckinClaim {
  kind: "morning" | "evening";
  day: string;
  receipt: string;
}

export interface CapturePreview {
  capture_token: string;
  app_name: string;
  window_title: string;
  byte_len: number;
  data_url: string;
}

export interface OfflineVoiceDraft {
  client_msg_id: string;
  session_id?: string | null;
  text: string;
  created_at_epoch: number;
}

export interface VocabularyConfig {
  terms: string[];
  replacements: Record<string, string>;
}

export interface VoiceEventPayload {
  state: CompanionState;
  rms: number;
  partialTranscript?: string | null;
  finalTranscript?: string | null;
  error?: string | null;
}

export enum SettingsSection {
  General = "general",
  Model = "model",
  Checkup = "checkup",
  Security = "security",
  Audit = "audit",
  Grants = "grants",
  Devices = "devices",
  Connectors = "connectors",
  Extensions = "extensions",
  Forgejo = "forgejo",
  Integrations = "integrations",
  Policies = "policies",
  Mcp = "mcp",
}

export enum PermissionState {
  NotDetermined = "not_determined",
  Granted = "granted",
  Denied = "denied",
  Restricted = "restricted",
  Unsupported = "unsupported",
}

export enum SystemSettingsPane {
  Microphone = "microphone",
  Speech = "speech",
  Camera = "camera",
  Accessibility = "accessibility",
  Notifications = "notifications",
  General = "general",
}

export enum CheckupStatus {
  Ok = "ok",
  Warn = "warn",
  Fail = "fail",
}

export enum CheckupActionKind {
  OpenSetup = "open_setup",
  OpenModelSettings = "open_model_settings",
  OpenArmory = "open_armory",
  OpenSettings = "open_settings",
  RetryCheckup = "retry_checkup",
  None = "none",
}

export interface CheckupRow {
  id: string;
  label: string;
  status: CheckupStatus | string;
  summary: string;
  action: CheckupActionKind | string;
  action_label?: string | null;
}

export interface CheckupReport {
  overall_status: CheckupStatus | string;
  generated_at: string;
  rows: CheckupRow[];
  technical_details?: Record<string, unknown>;
}

export interface VoiceMetadataItem {
  id: string;
  label: string;
  accent: string;
  tone: string;
  primary_locale: string;
  supported_locales: string[];
}

export enum WorkBoardStatus {
  Triage = "triage",
  Todo = "todo",
  Ready = "ready",
  Running = "running",
  Blocked = "blocked",
  Review = "review",
  Done = "done",
  Archived = "archived",
}

export enum WorkBoardAction {
  Promote = "promote",
  Block = "block",
  Unblock = "unblock",
  Retry = "retry",
  Cancel = "cancel",
  Pause = "pause",
  Resume = "resume",
  Archive = "archive",
  RequestReview = "request_review",
  RequestChanges = "request_changes",
  CompleteReview = "complete_review",
}

export interface WorkBoardTaskSummary {
  task_id: string;
  title: string;
  body?: string;
  goal_id: string;
  goal_revision?: number;
  status: WorkBoardStatus | string;
  task_revision: number;
  block_kind?: string | null;
  recovered_read_only?: boolean;
  capability_id?: string | null;
  input_artifact_id?: string | null;
  repository_review?: {
    repository_job_id?: string;
    job_id?: string;
    status?: string;
    [key: string]: unknown;
  } | null;
}

export enum WorkBoardCreateMode {
  BoardTask = "board-task",
  GeneralTask = "describe",
  ResearchDossier = "research",
  DocumentCompare = "document-compare",
}

export enum DocumentOutputSlot {
  Report = "report",
  Csv = "csv",
  Manifest = "manifest",
}

export enum TaskMethodReviewAction {
  Accept = "accept",
  Reject = "reject",
  Activate = "activate",
  Disable = "disable",
  Rollback = "rollback",
  Delete = "delete",
}

export enum RepoSourceRecoveryAction {
  ReconcileOriginalCleanup = "reconcile_original_cleanup",
  SettleOriginalHostBootCleanup = "settle_original_host_boot_cleanup",
}

export interface WorkBoardTaskTypeItem {
  id: string;
  label: string;
  description: string;
  capability_id?: string | null;
  available: boolean;
  unavailable_reason?: string | null;
}

export interface ResearchDossierSnapshot {
  task_id: string;
  task_revision: number;
  status: string;
  phase?: string | null;
  recoverable?: boolean;
  cancel_available?: boolean;
  report_available?: boolean;
  no_learning?: boolean;
  semantic_truth_verified?: boolean;
  costs?: Record<string, unknown> | null;
}

export interface DocumentComparisonSnapshot {
  task_id: string;
  task_revision: number;
  attempt_id?: string;
  job_id?: string;
  status: string;
  reason_code?: string | null;
  deadline_at?: string;
  attempt_count?: number;
  max_attempts?: number;
  cleanup_proven?: boolean;
  recoverable?: boolean;
  retryable?: boolean;
  quiescence_recorded?: boolean;
  cancel_requested?: boolean;
  report_available?: boolean;
  no_learning?: boolean;
  recovery_limit?: string;
  message?: string;
}

export interface RepoRepairPosture {
  kind?: string;
  profile?: string;
  isolation_claim?: string;
  network_isolation?: string;
  resource_enforcement?: string;
  host_access?: string;
  isolation_variant?: string;
  isolation_bwrap_sha256?: string;
  isolation_probe_sha256?: string;
  isolation_runtime_roots?: string;
  isolation_unavailable_reason?: string | null;
}

export interface RepoRepairSnapshot {
  job_id?: string;
  revision?: number;
  status?: string;
  executor_kind?: string;
  executor_profile?: string;
  executor_posture?: RepoRepairPosture | null;
  source_packet?: {
    packet_id?: string;
    state?: string;
    repository_ref?: string;
    base_snapshot_sha256?: string;
    source_manifest_sha256?: string;
    artifact_sha256?: string;
    revision?: number;
  } | null;
  egress?: {
    effective_profile_id?: string;
    effective_upstream?: string;
    effective_model_id?: string;
    [key: string]: unknown;
  } | null;
  repository_review?: {
    iteration_index?: number;
    iteration_id?: string;
    preparation_digest?: string;
    contact_state?: string;
    [key: string]: unknown;
  } | null;
  proposal?: {
    proposal_id?: string;
    revision?: number;
    approval_id?: string | null;
    status?: string;
  } | null;
  patch_proposal?: {
    proposal_id?: string;
    revision?: number;
    approval_id?: string | null;
    status?: string;
  } | null;
  approval?: {
    id?: string;
    approval_id?: string;
    status?: string;
  } | null;
  source_recovery?: Record<string, unknown> | null;
  recovery_action?: string | null;
}

export interface RepoRepairSourcePreview {
  job_id: string;
  status?: string;
  revision?: number;
  recovery_action?: string;
  repository_review?: {
    iteration_index?: number;
    iteration_id?: string;
    preparation_digest?: string;
    contact_state?: string;
  } | null;
  source_packet?: {
    packet_id?: string;
    repository_ref?: string;
    source_manifest_sha256?: string;
    artifact_sha256?: string;
    selected_files?: Array<{ path?: string; size_bytes?: number; sha256?: string; text?: string }>;
  } | null;
  egress?: {
    runtime_path?: string;
    effective_profile_id?: string;
    effective_upstream?: string;
    effective_model_id?: string;
    provider_plaintext_disclosure?: string;
    request_body?: { model?: string; [key: string]: unknown };
    request_body_digest?: string;
    request_route_digest?: string;
    egress_envelope_digest?: string;
    diagnostics_digest?: string;
    diagnostics?: unknown;
    redaction_version?: string;
    [key: string]: unknown;
  } | null;
}

export interface SaveMethodParameterOffer {
  offer_id: string;
  name?: string;
  [key: string]: unknown;
}

export interface SaveMethodEligibility {
  task_id: string;
  expected_revision: number;
  eligible: boolean;
  reason_code?: string | null;
  source_attempt?: string | null;
  parameter_offers?: SaveMethodParameterOffer[];
  behavior_changed?: boolean;
  quality_evidence?: string;
}

export interface TaskMethodSnapshot {
  proposal_id: string;
  status: string;
  expected_revision: number;
  artifact_digest?: string;
  digest?: string;
  scope_digest?: string;
  configured_baseline?: boolean;
  active_binding?: Record<string, unknown> | null;
}

export interface WorkBoardTaskDetail extends WorkBoardTaskSummary {
  attempts?: Array<{ attempt_id?: string; status?: string; workflow_run_id?: string }>;
  parents?: string[];
  children?: string[];
}

export interface AuditEventItem {
  id?: string | number;
  session_id?: string | null;
  actor?: string;
  event_type: string;
  tool_name?: string | null;
  risk_level?: string | null;
  summary?: string;
  created_at?: string;
}

export interface EffectiveGrantItem {
  grant_id: string;
  kind?: string;
  label?: string;
  title?: string;
  scope?: string;
  status?: string;
  revision?: number;
  controls?: string[];
}

export interface VaultKeyItem {
  key: string;
  created_at?: string;
  updated_at?: string;
}

export interface PairedDeviceItem {
  id: string;
  kind: "coach_phone" | "desktop_daemon" | "node";
  label: string;
  state: string;
  detail?: string;
}

export enum McpCardState {
  InstalledOff = "installed_off",
  OnNoTools = "on_no_tools",
  On = "on",
  ServerDown = "server_down",
  OffInSetup = "off_in_setup",
}

export enum ReviewedConnectionState {
  Preparing = "preparing",
  Ready = "ready",
  Revoking = "revoking",
  Revoked = "revoked",
  NeedsReconnect = "needs_reconnect",
}

export interface McpConnectorTool {
  name: string;
  kind: string;
  allowed: boolean;
}

export interface McpConnectorCard {
  server: string;
  connector_id: string;
  display_name: string;
  url?: string;
  credential_configured?: boolean;
  state: McpCardState;
  enabled: boolean;
  connected: boolean;
  card_managed: boolean;
  sends_always_ask: boolean;
  packaged: boolean;
  package?: string | null;
  store_source?: string;
  editable?: boolean;
  allowed_count: number;
  left_off?: {
    name_collisions?: number;
    unshowable?: number;
    look_alike?: number;
  };
  tools: McpConnectorTool[];
}

export interface ReviewedConnectorGrant {
  grant_id: string;
  capability_id?: string;
  state: string;
  revision: number;
  model_egress_allowed?: boolean;
}

export interface ReviewedConnectorConnection {
  connection_id: string;
  connector_id: string;
  state: ReviewedConnectionState | string;
  revision: number;
  account_label?: string | null;
  grants?: ReviewedConnectorGrant[];
}

export type ReviewedConnectorAuthMethodKind =
  | "oauth2_pkce"
  | "oauth2_imported"
  | "api_token"
  | "password_session"
  | "local_cli"
  | "mcp_server";

export interface ReviewedConnectorAuthMethod {
  id: string;
  kind?: ReviewedConnectorAuthMethodKind;
  revoke_supported?: boolean;
}

export interface ReviewedConnectorCapability {
  id: string;
  kind: "read" | "draft" | "send" | string;
  description?: string;
  grant_selectors?: string[];
}

export interface ReviewedConnectorItem {
  connector_id: string;
  display_name: string;
  enabled: boolean;
  runtime: boolean;
  available: boolean;
  unavailable_reason?: string | null;
  auth_methods?: ReviewedConnectorAuthMethod[];
  capabilities?: ReviewedConnectorCapability[];
  connections: ReviewedConnectorConnection[];
}

export interface MailConnectionItem {
  connection_id: string;
  service: string;
  label: string;
  revision: number;
  state: string;
  scope_status: string;
  provider_scopes_verified?: boolean;
}

export interface MailReadConsentItem {
  consent_id: string;
  connection_id: string;
  state: string;
  source_read_allowed: boolean;
  model_egress_allowed: boolean;
  expires_at: string;
}

export interface CalendarConnectionItem {
  connection_id: string;
  service: string;
  label: string;
  revision: number;
  state: string;
  updated_at?: string;
}

export interface GitHubActivitySourceSummary {
  id?: string | null;
  state: string;
  revision: number;
  identity_login?: string | null;
  stopped_reason?: string | null;
}

export interface GitHubActivityStatus {
  source?: GitHubActivitySourceSummary | null;
  message?: string | null;
  ownership_required?: boolean;
}

export interface ForgejoConnectionStatus {
  configured: boolean;
  connection_id?: string | null;
  revision: number;
  state: string;
  site_profile?: string;
  provider_login?: string;
  read_consent_active?: boolean;
  available?: boolean;
}

export interface TelegramConsentEntry {
  configured: boolean;
  state?: string;
  expires_at?: string | null;
}

export interface TelegramStatusSummary {
  configured: boolean;
  pairing_state: string;
  transport_mode?: string;
  live_transport?: boolean;
  polling_enabled?: boolean;
  bot_username?: string;
  pairing_code?: string;
  deep_link?: string;
  briefing_route_enabled?: boolean;
  consent?: Record<string, TelegramConsentEntry>;
}

export interface TelegramOutboxSummary {
  id: string;
  status: string;
  kind?: string;
  created_at?: string;
}

export enum RoutineLifecycleState {
  Prepared = "prepared",
  Draft = "draft",
  Active = "active",
  Paused = "paused",
  Revoked = "revoked",
}

export enum SourceWatchState {
  Active = "active",
  Paused = "paused",
  Revoked = "revoked",
  Blocked = "blocked",
}

export enum GovernedScheduleState {
  Active = "active",
  Paused = "paused",
  Revoked = "revoked",
  Expired = "expired",
}

export enum ProactiveInboxFilter {
  All = "all",
  GuardianInbox = "guardian_inbox",
  CoachCheckin = "coach_checkin",
  Other = "other",
}

export enum OwnershipAccess {
  RecoveredReadOnly = "recovered_read_only",
}

export interface GuardianRoutineItem {
  id: string;
  name: string;
  state: RoutineLifecycleState | string;
  revision: number;
  current_version?: number | null;
  ownership_access?: OwnershipAccess | string;
  package?: {
    status?: string;
  };
}

export interface SourceWatchSourceSummary {
  label?: string;
  kind?: string;
  target?: string;
}

export interface SourceWatchItem {
  id: string;
  goal_id: string;
  state: SourceWatchState | string;
  capability_id: string;
  plan_revision: number;
  write_mode: string;
  sources?: SourceWatchSourceSummary[];
  schedule?: {
    enabled?: boolean;
    configured_enabled?: boolean;
    cron?: string;
  };
  active_job_id?: string | null;
  active_job_fence?: number | null;
  last_status?: string | null;
  last_error_code?: string | null;
}

export interface GovernedScheduleBindingItem {
  binding_id: string;
  capability_id: string;
  action_type: string;
  goal_id: string;
  cadence: {
    kind?: string;
    timezone?: string;
    daily_hour?: number | null;
    daily_minute?: number | null;
  };
  binding_revision: number;
  expires_at?: string | null;
  state: GovernedScheduleState | string;
  last_slot_utc?: string | null;
  latest_occurrence?: {
    state?: string;
    slot_utc?: string | null;
    failure_code?: string | null;
  } | null;
}

// ─── P4: Artifacts, Document Builds, Browser Jobs & Today Strip ────────────

export enum CodexTab {
  Memory = "memory",
  EntityWiki = "entity_wiki",
  Artifacts = "artifacts",
}

export enum ArtifactsDeskSection {
  Screen = "screen",
  Documents = "documents",
  Browser = "browser",
}

export enum DocumentBuildState {
  Reserved = "reserved",
  Staged = "staged",
  Bound = "bound",
  Rendering = "rendering",
  Reaping = "reaping",
  Unknown = "unknown",
  Completed = "completed",
  Degraded = "degraded",
  CleanupTombstone = "cleanup_tombstone",
  Deleted = "deleted",
}

export enum BrowserJobStatus {
  Queued = "queued",
  Running = "running",
  Completed = "completed",
  Closed = "closed",
  Blocked = "blocked",
  Failed = "failed",
}

export interface ScreenArtifactLinks {
  id?: string | null;
  created_at?: string | null;
  provider?: string | null;
  image_url: string;
  analysis_url: string;
  image_available?: boolean;
  provider_output_url?: string | null;
}

export interface ScreenArtifactItem {
  observation_id: string;
  timestamp: string;
  app?: string | null;
  window_title?: string | null;
  activity?: string | null;
  project?: string | null;
  summary?: string | null;
  artifacts: ScreenArtifactLinks;
}

export interface ScreenArtifactAnalysisResponse {
  provider?: string | null;
  summary?: string | null;
  activity?: string | null;
  project?: string | null;
  image_sha256?: string | null;
  image_available?: boolean;
  analysis_available?: boolean;
  analysis?: Record<string, unknown> | null;
}

export interface DocumentBuildItem {
  build_id: string;
  build_ref: string;
  revision: number;
  state: DocumentBuildState | string;
  goal_id: string;
  goal_revision?: number;
  task_id?: string | null;
  original_deadline?: string | null;
  reason_code?: string | null;
  quota_reserved_bytes?: number;
  no_learning?: boolean;
  provider_contacts?: number;
}

export interface DocumentBuildOutputInfo {
  editable?: Record<string, unknown> | null;
  pdf?: Record<string, unknown> | null;
  [key: string]: unknown;
}

export interface BrowserInteractionJobItem {
  job_id: string;
  capability_id?: string;
  revision: number;
  fencing_token: number;
  status: BrowserJobStatus | string;
  durable_status?: string;
  live: boolean;
  blocked_reason?: string | null;
  recovery?: string | null;
  history?: Array<Record<string, unknown>>;
}

export interface BrowserCleanupCandidateItem {
  job_id: string;
  durable_status?: string | null;
  physical_proof_state?: string | null;
  [key: string]: unknown;
}

export interface TodaySourcePill {
  id: string;
  label: string;
  detail: string;
  tone: BadgeTone;
  prompt: string;
}

// ─── P5: Dedicated Operator-Owned Browser Profile (#1316) ──────────────────

export enum DedicatedBrowserProfileState {
  Disabled = "disabled",
  Ready = "ready",
  Active = "active",
  Revoked = "revoked",
}

export interface DedicatedBrowserProfileSummary {
  configured: boolean;
  profile_slug: string | null;
  profile_dir: string | null;
  state: DedicatedBrowserProfileState;
  revision: number;
  allowed_origins: string[];
  kill_switch_active: boolean;
  active_session_id: string | null;
  unclosed_session_id?: string | null;
  paused_handoff_id?: string | null;
  cookie_import_blocked: boolean;
  exact_approval_required_actions: string[];
  created_at: string | null;
  updated_at: string | null;
  revoked_at: string | null;
}

export interface BrowserEdgeRelayNodeSummary {
  node_id: string;
  label: string;
  status: MeshNodeStatus;
  platform: MeshPlatform;
  paired: boolean;
  revoked: boolean;
  can_dispatch: boolean;
  browser_capability_state: NodeCapabilityState;
  mcp_servers: string[];
  has_dsh_browser_agent: boolean;
}

export interface BrowserEdgeRelayStatus {
  available: boolean;
  server_name: string;
  paired_browser_nodes: BrowserEdgeRelayNodeSummary[];
  kill_switch_active: boolean;
  profile_revoked: boolean;
  profile_state: string;
  blocked_reason: string | null;
  site_policy_note: string;
}

// ─── P6: Multi-Device Mesh Grid & Targeted Node Dispatch ───────────────────

export enum MeshNodeKind {
  CoreHost = "core_host",
  DesktopDaemon = "desktop_daemon",
  CoachPhone = "coach_phone",
  NodeAdapter = "node_adapter",
}

export enum MeshNodeStatus {
  Online = "online",
  Stale = "stale",
  Offline = "offline",
  Revoked = "revoked",
  Unpaired = "unpaired",
}

export enum MeshPlatform {
  Macos = "macos",
  Linux = "linux",
  Ios = "ios",
  Unknown = "unknown",
}

export enum MeshDispatchAction {
  Ping = "ping",
  Capabilities = "capabilities",
  McpTool = "mcp_tool",
}

export enum MeshDispatchStatus {
  Completed = "completed",
  Refused = "refused",
  Unavailable = "unavailable",
}

export enum NodeCapabilityKind {
  McpServer = "mcp_server",
  Cli = "cli",
  Browser = "browser",
  DesktopControl = "desktop_control",
  Voice = "voice",
  Connector = "connector",
}

export enum NodeCapabilityState {
  Ready = "ready",
  NeedsAuth = "needs_auth",
  NeedsSetup = "needs_setup",
  Offline = "offline",
  Blocked = "blocked",
  Disabled = "disabled",
}

export enum NodeCapabilityRiskTier {
  ReadOnly = "read_only",
  LowRiskLocal = "low_risk_local",
  ApprovalRequired = "approval_required",
  HighRisk = "high_risk",
}

export enum NodeCapabilitySetupAction {
  OauthOnCore = "oauth_on_core",
  CheckOnNode = "check_on_node",
  OpenNodeConfig = "open_node_config",
  PairNode = "pair_node",
  InstallPack = "install_pack",
}

export interface NodeCapabilityItem {
  id: string;
  kind: NodeCapabilityKind;
  target_node_id: string;
  display_name: string;
  state: NodeCapabilityState;
  risk_tier: NodeCapabilityRiskTier;
  auth_hint: string | null;
  setup_action: NodeCapabilitySetupAction | null;
  tools: string[];
  checked_at: string | null;
}

export interface MeshNodeSummary {
  node_id: string;
  label: string;
  kind: MeshNodeKind;
  platform: MeshPlatform;
  status: MeshNodeStatus;
  paired: boolean;
  revoked: boolean;
  can_dispatch: boolean;
  can_revoke: boolean;
  action_authority: boolean;
  capabilities: string[];
  mcp_servers: string[];
  typed_capabilities?: NodeCapabilityItem[];
  last_seen_at: string | null;
  degraded_state: string | null;
  spool_count: number;
  spool_bytes: number;
  extension_id: string | null;
  reference: string | null;
  pairing_id: string | null;
}

export interface MeshNodeProbeResponse {
  node_id: string;
  label: string;
  kind: MeshNodeKind;
  status: MeshNodeStatus;
  probed_at: string;
  bridge_reachable: boolean | null;
  edge_mcp_servers: string[];
  mcp_servers: string[];
  capabilities: string[];
  typed_capabilities: NodeCapabilityItem[];
  in_doubt_calls?: Array<Record<string, unknown>>;
}

export interface DeviceMeshSnapshot {
  generated_at: string;
  online_count: number;
  total_count: number;
  nodes: MeshNodeSummary[];
}

export interface MeshDispatchResponse {
  node_id: string;
  action: MeshDispatchAction;
  status: MeshDispatchStatus;
  checked_at: string;
  node_status: MeshNodeStatus;
  tool_name: string | null;
  server_name: string | null;
  output: string | null;
  capabilities: string[];
  mcp_servers: string[];
  reason_code: string | null;
}

// ─── S5: Entity Wiki, Knowledge Graph, Judgment Rules & Reviewed SKILL.md ──

export enum WikiCategory {
  People = "People",
  Projects = "Projects",
  Repos = "Repos",
  Decisions = "Decisions",
}

export enum EntityWikiViewMode {
  Graph = "graph",
  List = "list",
}

export interface EntityGraphNodeItem {
  entity_id: string;
  canonical_name: string;
  entity_type: string;
  category: WikiCategory | string;
  active_fact_count: number;
}

export interface EntityGraphPayload {
  nodes: EntityGraphNodeItem[];
  edges: EntityGraphEdgeItem[];
  category_counts: Record<string, number>;
  total_node_count?: number;
  total_edge_count?: number;
  truncated?: boolean;
}

export interface EntityWikiCitation {
  source_kind: string;
  source_id: string;
  excerpt: string | null;
  proposal_id?: string;
  added_by?: string;
}

export interface EntityWikiFactItem {
  fact_id: string;
  entity_id: string;
  predicate: string;
  value_text: string;
  object_entity_id: string | null;
  object_entity_name: string | null;
  status: string;
  revision: number;
  operator_edited: boolean;
  superseded_by_fact_id: string | null;
  origin_proposal_id?: string;
  citations: EntityWikiCitation[];
}

export interface EntityGraphEdgeItem {
  source_entity_id: string;
  target_entity_id: string;
  source_entity_name: string;
  target_entity_name: string;
  source_category: string;
  target_category: string;
  predicate: string;
  evidence_count: number;
  fact_ids: string[];
}

export interface EntityWikiSummaryItem {
  entity_id: string;
  canonical_name: string;
  entity_type: string;
  category: WikiCategory | string;
  active_fact_count: number;
  edge_count: number;
  updated_at: string | null;
}

export interface EntityWikiPageItem {
  entity_id: string;
  canonical_name: string;
  entity_type: string;
  category: WikiCategory | string;
  markdown: string;
  facts: EntityWikiFactItem[];
  history: EntityWikiFactItem[];
  neighbors: EntityGraphEdgeItem[];
  content_digest: string;
}

export enum SkillDraftStatus {
  PendingReview = "pending_review",
  Activated = "activated",
  Rejected = "rejected",
}

export interface SkillDraftItem {
  draft_id: string;
  skill_name: string;
  file_name: string;
  description: string;
  provenance_trace_id: string;
  required_permissions: string[];
  declared_permissions: string[];
  requires_tools: string[];
  elevated_permissions?: string[];
  draft_content: string;
  unified_diff: string;
  is_update: boolean;
  status: SkillDraftStatus | string;
  revision: number;
  draft_digest: string;
  created_at: string;
  updated_at: string;
  activated_path?: string | null;
  rejection_reason?: string | null;
}

export enum JudgmentRuleStatus {
  PendingReview = "pending_review",
  Accepted = "accepted",
  Rejected = "rejected",
  Reverted = "reverted",
}

export enum JudgmentRuleAction {
  Accept = "accept",
  EditAndAccept = "edit_and_accept",
  Reject = "reject",
  Revert = "revert",
}

export interface JudgmentRuleDraftItem {
  draft_id: string;
  clue_kind: string;
  scope: string;
  proposed_rule_text: string;
  accepted_rule_text: string | null;
  evidence_ids: string[];
  clue_count: number;
  status: JudgmentRuleStatus | string;
  revision: number;
  preview_digest: string;
  active_memory_id: string | null;
  created_at: string;
  updated_at: string;
}

export enum StandingGoalStatus {
  Active = "active",
  Paused = "paused",
  Completed = "completed",
  Failed = "failed",
  BudgetExhausted = "budget_exhausted",
  Cancelled = "cancelled",
}

export enum StandingGoalExitGateKind {
  FileExists = "file_exists",
  FileContains = "file_contains",
  JsonFieldEquals = "json_field_equals",
  TaskStatusEquals = "task_status_equals",
  CommandExitZero = "command_exit_zero",
}

export interface StandingGoalExitGate {
  gate_id: string;
  kind: StandingGoalExitGateKind | string;
  description?: string;
  relative_path?: string | null;
  pattern?: string | null;
  json_path?: string | null;
  expected_value?: string | number | boolean | null;
  task_id?: string | null;
  expected_task_status?: string | null;
  argv?: string[];
}

export interface StandingGoalCheckpoint {
  iteration: number;
  recorded_at: string;
  elapsed_seconds: number;
  all_gates_passed: boolean;
  status_after: StandingGoalStatus | string;
  note?: string;
  checkpoint_digest: string;
}

export interface StandingGoalContract {
  contract_id: string;
  goal_id: string;
  title: string;
  exit_gates: StandingGoalExitGate[];
  max_iterations: number;
  max_wall_clock_seconds: number;
  status: StandingGoalStatus | string;
  iteration_count: number;
  revision: number;
  created_at?: string | null;
  updated_at?: string | null;
  checkpoints?: StandingGoalCheckpoint[];
}

export enum CatalogSearchKind {
  Connection = "connection",
  Skill = "skill",
  Pack = "pack",
  Blueprint = "blueprint",
  Routine = "routine",
  Tool = "tool",
  Setting = "setting",
}

export enum SchemaFieldGroup {
  Data = "data",
  Options = "options",
}

export enum SchemaFieldInput {
  Text = "text",
  Password = "password",
  Url = "url",
  Select = "select",
  Checkbox = "checkbox",
}

export interface SchemaFieldSpec {
  key: string;
  label: string;
  input: SchemaFieldInput | "text" | "password" | "url" | "select" | "checkbox";
  group?: SchemaFieldGroup | "data" | "options";
  required?: boolean;
  sensitive?: boolean;
  hasStoredSecret?: boolean;
  placeholder?: string;
  help_md?: string;
  options?: string[];
}

export interface ConnectionTestReceipt {
  ok: boolean;
  message: string;
  latency_ms?: number | null;
}

export interface CatalogSearchEntry {
  id: string;
  kind: CatalogSearchKind | string;
  title: string;
  subtitle?: string;
  description?: string;
  status?: string;
  installed?: boolean | null;
  target_view?: string | null;
  target_section?: string | null;
  focus_target?: string | null;
  group?: SchemaFieldGroup | string | null;
  help_md?: string;
  tags?: string[];
}

export interface CatalogSearchResponse {
  query: string;
  kind?: CatalogSearchKind | string | null;
  total: number;
  items: CatalogSearchEntry[];
}
