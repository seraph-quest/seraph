// Extension studio normalisers and draft builders (#1516).
// Moved verbatim from CockpitView.tsx; behaviour is unchanged.
import type {
  ExtensionApprovalProfile,
  ExtensionCompatibilityInfo,
  ExtensionContributionHealth,
  ExtensionContributionInfo,
  ExtensionContributionPermissionProfile,
  ExtensionCapabilityContract,
  ExtensionConnectorSummary,
  ExtensionRollbackSnapshotInfo,
  ExtensionDiagnosticsSummary,
  ExtensionIssueInfo,
  ExtensionLifecycleApprovalDetail,
  ExtensionLifecycleInfo,
  ExtensionLoadErrorInfo,
  ExtensionPackageInfo,
  ExtensionPermissionSummary,
  ExtensionStudioFileInfo,
  ExtensionToggleTargetInfo,
  OperatorEntity,
} from "./cockpitViewTypes";
export function managedFileName(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (!trimmed) return null;
  const segments = trimmed.split(/[\\/]/).filter(Boolean);
  const candidate = segments[segments.length - 1];
  return candidate && candidate.trim() ? candidate.trim() : null;
}

export function normalizeExtensionStudioFile(value: Record<string, unknown>): ExtensionStudioFileInfo | null {
  if (typeof value.key !== "string" || typeof value.reference !== "string" || typeof value.label !== "string") {
    return null;
  }
  const role = value.role === "manifest" ? "manifest" : "contribution";
  return {
    key: value.key,
    role,
    reference: value.reference,
    resolved_path: typeof value.resolved_path === "string" ? value.resolved_path : null,
    label: value.label,
    display_type: typeof value.display_type === "string" ? value.display_type : "file",
    contribution_type: typeof value.contribution_type === "string" ? value.contribution_type : null,
    format: typeof value.format === "string" ? value.format : "text",
    editable: Boolean(value.editable),
    save_supported: Boolean(value.save_supported),
    validation_supported: Boolean(value.validation_supported),
    loaded: value.loaded !== false,
    name: typeof value.name === "string" ? value.name : null,
    status: typeof value.status === "string" ? value.status : null,
    source: typeof value.source === "string" ? value.source : null,
  };
}

export function normalizeExtensionIssue(value: Record<string, unknown>): ExtensionIssueInfo | null {
  if (
    typeof value.code !== "string"
    || typeof value.severity !== "string"
    || typeof value.message !== "string"
  ) {
    return null;
  }
  return {
    code: value.code,
    severity: value.severity,
    message: value.message,
    contribution_type: typeof value.contribution_type === "string" ? value.contribution_type : null,
    reference: typeof value.reference === "string" ? value.reference : null,
    suggested_fix: typeof value.suggested_fix === "string" ? value.suggested_fix : null,
  };
}

export function normalizeExtensionLoadError(value: Record<string, unknown>): ExtensionLoadErrorInfo | null {
  if (
    typeof value.source !== "string"
    || typeof value.message !== "string"
    || typeof value.phase !== "string"
  ) {
    return null;
  }
  return {
    source: value.source,
    message: value.message,
    phase: value.phase,
    details: Array.isArray(value.details)
      ? value.details.flatMap((entry) => (
        entry && typeof entry === "object" && !Array.isArray(entry)
          ? [entry as Record<string, unknown>]
          : []
      ))
      : [],
  };
}

export function normalizeExtensionToggleTarget(value: Record<string, unknown>): ExtensionToggleTargetInfo | null {
  if (typeof value.type !== "string" || typeof value.name !== "string") {
    return null;
  }
  return {
    type: value.type,
    name: value.name,
  };
}

export function normalizeExtensionPermissionSummary(value: unknown): ExtensionPermissionSummary | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  return {
    status: typeof record.status === "string" ? record.status : "unknown",
    ok: Boolean(record.ok),
    required: record.required && typeof record.required === "object" && !Array.isArray(record.required)
      ? record.required as Record<string, unknown>
      : {},
    missing: record.missing && typeof record.missing === "object" && !Array.isArray(record.missing)
      ? record.missing as Record<string, unknown>
      : {},
    risk_level: typeof record.risk_level === "string" ? record.risk_level : "low",
  };
}

export function normalizeExtensionApprovalProfile(value: unknown): ExtensionApprovalProfile | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  return {
    requires_runtime_approval: Boolean(record.requires_runtime_approval),
    runtime_behavior: typeof record.runtime_behavior === "string" ? record.runtime_behavior : "never",
    requires_lifecycle_approval: Boolean(record.requires_lifecycle_approval),
    lifecycle_boundaries: Array.isArray(record.lifecycle_boundaries)
      ? record.lifecycle_boundaries.filter((entry): entry is string => typeof entry === "string")
      : [],
    risk_level: typeof record.risk_level === "string" ? record.risk_level : "low",
  };
}

export function normalizeContributionPermissionProfile(value: unknown): ExtensionContributionPermissionProfile | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  return {
    status: typeof record.status === "string" ? record.status : "unknown",
    requires_network: Boolean(record.requires_network),
    missing_network: Boolean(record.missing_network),
    requires_approval: Boolean(record.requires_approval),
    approval_behavior: typeof record.approval_behavior === "string" ? record.approval_behavior : "never",
    missing_tools: Array.isArray(record.missing_tools)
      ? record.missing_tools.filter((entry): entry is string => typeof entry === "string")
      : [],
    missing_execution_boundaries: Array.isArray(record.missing_execution_boundaries)
      ? record.missing_execution_boundaries.filter((entry): entry is string => typeof entry === "string")
      : [],
  };
}

export function normalizeContributionHealth(value: unknown): ExtensionContributionHealth | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  return {
    state: typeof record.state === "string" ? record.state : "unknown",
    summary: typeof record.summary === "string" ? record.summary : null,
    ready: typeof record.ready === "boolean" ? record.ready : undefined,
    enabled: typeof record.enabled === "boolean" ? record.enabled : undefined,
    configured: typeof record.configured === "boolean" ? record.configured : undefined,
    connected: typeof record.connected === "boolean" ? record.connected : undefined,
    error: typeof record.error === "string" ? record.error : null,
  };
}

export function normalizeExtensionConnectorSummary(value: unknown): ExtensionConnectorSummary | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  return {
    total: typeof record.total === "number" ? record.total : 0,
    ready: typeof record.ready === "number" ? record.ready : 0,
    states: record.states && typeof record.states === "object" && !Array.isArray(record.states)
      ? Object.fromEntries(
        Object.entries(record.states as Record<string, unknown>).flatMap(([key, entry]) => (
          typeof entry === "number" ? [[key, entry]] : []
        )),
      )
      : {},
  };
}

export function normalizeExtensionCompatibility(value: unknown): ExtensionCompatibilityInfo | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const record = value as Record<string, unknown>;
  if (typeof record.seraph !== "string") return null;
  return {
    seraph: record.seraph,
    current_version: typeof record.current_version === "string" ? record.current_version : null,
    compatible: typeof record.compatible === "boolean" ? record.compatible : undefined,
  };
}

export function normalizeExtensionDiagnosticsSummary(value: unknown): ExtensionDiagnosticsSummary | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const record = value as Record<string, unknown>;
  return {
    issue_count: typeof record.issue_count === "number" ? record.issue_count : 0,
    error_issue_count: typeof record.error_issue_count === "number" ? record.error_issue_count : 0,
    warning_issue_count: typeof record.warning_issue_count === "number" ? record.warning_issue_count : 0,
    load_error_count: typeof record.load_error_count === "number" ? record.load_error_count : 0,
    degraded_contribution_count: typeof record.degraded_contribution_count === "number" ? record.degraded_contribution_count : 0,
    degraded_connector_count: typeof record.degraded_connector_count === "number" ? record.degraded_connector_count : 0,
    state_counts:
      record.state_counts && typeof record.state_counts === "object" && !Array.isArray(record.state_counts)
        ? (Object.fromEntries(
          Object.entries(record.state_counts as Record<string, unknown>)
            .filter(([, count]) => typeof count === "number"),
        ) as Record<string, number>)
        : {},
    highlighted_messages: Array.isArray(record.highlighted_messages)
      ? record.highlighted_messages.filter((entry): entry is string => typeof entry === "string")
      : [],
  };
}
export function normalizeExtensionContribution(value: Record<string, unknown>): ExtensionContributionInfo | null {
  if (typeof value.type !== "string" || typeof value.reference !== "string") {
    return null;
  }
  const readString = (field: string) => (typeof value[field] === "string" ? value[field] as string : null);
  const readStringList = (field: string) => (
    Array.isArray(value[field]) ? value[field].filter((entry): entry is string => typeof entry === "string") : []
  );
  return {
    type: value.type,
    reference: value.reference,
    resolved_path: readString("resolved_path"),
    name: readString("name"),
    description: readString("description"),
    status: readString("status"),
    loaded: typeof value.loaded === "boolean" ? value.loaded : true,
    enabled: typeof value.enabled === "boolean" ? value.enabled : null,
    configured: typeof value.configured === "boolean" ? value.configured : null,
    default_enabled: typeof value.default_enabled === "boolean" ? value.default_enabled : null,
    availability: readString("availability"),
    source: readString("source"),
    platform: readString("platform"),
    provider_kind: readString("provider_kind"),
    trigger_type: readString("trigger_type"),
    schedule: readString("schedule"),
    endpoint: readString("endpoint"),
    topic: readString("topic"),
    adapter_kind: readString("adapter_kind"),
    transport: readString("transport"),
    source_type: readString("source_type"),
    runtime_profile: readString("runtime_profile"),
    surface_kind: readString("surface_kind"),
    preferred_panel: readString("preferred_panel"),
    output_surface: readString("output_surface"),
    effective_output_surface: readString("effective_output_surface"),
    health: normalizeContributionHealth(value.health),
    permission_profile: normalizeContributionPermissionProfile(value.permission_profile),
    capability_contract:
      value.capability_contract && typeof value.capability_contract === "object" && !Array.isArray(value.capability_contract)
        ? value.capability_contract as ExtensionCapabilityContract
        : null,
    capability_enforcement:
      value.capability_enforcement && typeof value.capability_enforcement === "object" && !Array.isArray(value.capability_enforcement)
        ? value.capability_enforcement as Record<string, unknown>
        : null,
    config_fields: Array.isArray(value.config_fields)
      ? value.config_fields.flatMap((entry) => (
        entry && typeof entry === "object" && !Array.isArray(entry) ? [entry as Record<string, unknown>] : []
      ))
      : [],
    config_keys: readStringList("config_keys"),
    capabilities: readStringList("capabilities"),
    delivery_modes: readStringList("delivery_modes"),
    requires_network: Boolean(value.requires_network),
    requires_daemon: Boolean(value.requires_daemon),
    approval_behavior: readString("approval_behavior"),
    requires_approval: typeof value.requires_approval === "boolean" ? value.requires_approval : undefined,
  };
}

export function normalizeExtensionLifecycle(value: unknown): ExtensionLifecycleInfo | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const record = value as Record<string, unknown>;
  const rollbackSnapshots = Array.isArray(record.rollback_snapshots)
    ? record.rollback_snapshots.flatMap((entry): ExtensionRollbackSnapshotInfo[] => {
      if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
      const snapshot = entry as Record<string, unknown>;
      if (typeof snapshot.id !== "string" || !snapshot.id.trim()) return [];
      return [{
        id: snapshot.id,
        path: typeof snapshot.path === "string" ? snapshot.path : null,
        version: typeof snapshot.version === "string" ? snapshot.version : null,
        digest: typeof snapshot.digest === "string" ? snapshot.digest : null,
        reason: typeof snapshot.reason === "string" ? snapshot.reason : null,
        created_at: typeof snapshot.created_at === "string" ? snapshot.created_at : null,
      }];
    })
    : [];
  const quarantineRecord = (
    record.quarantine && typeof record.quarantine === "object" && !Array.isArray(record.quarantine)
      ? record.quarantine as Record<string, unknown>
      : null
  );
  return {
    rollback_snapshots: rollbackSnapshots,
    quarantine: quarantineRecord
      ? {
        active: typeof quarantineRecord.active === "boolean" ? quarantineRecord.active : false,
        state: typeof quarantineRecord.state === "string" ? quarantineRecord.state : null,
        reason: typeof quarantineRecord.reason === "string" ? quarantineRecord.reason : null,
        updated_at: typeof quarantineRecord.updated_at === "string" ? quarantineRecord.updated_at : null,
      }
      : null,
    last_event: record.last_event && typeof record.last_event === "object" && !Array.isArray(record.last_event)
      ? record.last_event as Record<string, unknown>
      : null,
  };
}

export function normalizeExtensionPackage(value: Record<string, unknown>): ExtensionPackageInfo | null {
  if (
    typeof value.id !== "string"
    || typeof value.display_name !== "string"
    || typeof value.kind !== "string"
    || typeof value.trust !== "string"
    || typeof value.source !== "string"
    || typeof value.location !== "string"
    || typeof value.status !== "string"
  ) {
    return null;
  }
  const studioFiles = Array.isArray(value.studio_files)
    ? value.studio_files.flatMap((entry) => (
      entry && typeof entry === "object" && !Array.isArray(entry)
        ? [normalizeExtensionStudioFile(entry as Record<string, unknown>)].filter(Boolean) as ExtensionStudioFileInfo[]
        : []
    ))
    : [];
  const issues = Array.isArray(value.issues)
    ? value.issues.flatMap((entry) => (
      entry && typeof entry === "object" && !Array.isArray(entry)
        ? [normalizeExtensionIssue(entry as Record<string, unknown>)].filter(Boolean) as ExtensionIssueInfo[]
        : []
    ))
    : [];
  const loadErrors = Array.isArray(value.load_errors)
    ? value.load_errors.flatMap((entry) => (
      entry && typeof entry === "object" && !Array.isArray(entry)
        ? [normalizeExtensionLoadError(entry as Record<string, unknown>)].filter(Boolean) as ExtensionLoadErrorInfo[]
        : []
    ))
    : [];
  const toggleTargets = Array.isArray(value.toggle_targets)
    ? value.toggle_targets.flatMap((entry) => (
      entry && typeof entry === "object" && !Array.isArray(entry)
        ? [normalizeExtensionToggleTarget(entry as Record<string, unknown>)].filter(Boolean) as ExtensionToggleTargetInfo[]
        : []
    ))
    : [];
  const contributions = Array.isArray(value.contributions)
    ? value.contributions.flatMap((entry) => (
      entry && typeof entry === "object" && !Array.isArray(entry)
        ? [normalizeExtensionContribution(entry as Record<string, unknown>)].filter(Boolean) as ExtensionContributionInfo[]
        : []
    ))
    : [];
  return {
    id: value.id,
    display_name: value.display_name,
    version: typeof value.version === "string" ? value.version : null,
    version_line: typeof value.version_line === "string" ? value.version_line : null,
    kind: value.kind,
    trust: value.trust,
    source: value.source,
    location: value.location,
    status: value.status,
    summary: typeof value.summary === "string" ? value.summary : null,
    description: typeof value.description === "string" ? value.description : null,
    compatibility: normalizeExtensionCompatibility(value.compatibility),
    publisher:
      value.publisher && typeof value.publisher === "object" && !Array.isArray(value.publisher)
        ? {
          name: String((value.publisher as Record<string, unknown>).name ?? ""),
          homepage:
            typeof (value.publisher as Record<string, unknown>).homepage === "string"
              ? String((value.publisher as Record<string, unknown>).homepage)
              : null,
          support:
            typeof (value.publisher as Record<string, unknown>).support === "string"
              ? String((value.publisher as Record<string, unknown>).support)
              : null,
        }
        : null,
    diagnostics_summary: normalizeExtensionDiagnosticsSummary(value.diagnostics_summary),
    issues,
    load_errors: loadErrors,
    toggle_targets: toggleTargets,
    toggleable_contribution_types: Array.isArray(value.toggleable_contribution_types)
      ? value.toggleable_contribution_types.filter((entry): entry is string => typeof entry === "string")
      : [],
    passive_contribution_types: Array.isArray(value.passive_contribution_types)
      ? value.passive_contribution_types.filter((entry): entry is string => typeof entry === "string")
      : [],
    enable_supported: Boolean(value.enable_supported),
    disable_supported: Boolean(value.disable_supported),
    removable: Boolean(value.removable),
    enabled_scope: typeof value.enabled_scope === "string" ? value.enabled_scope : "none",
    configurable: Boolean(value.configurable),
    metadata_supported: Boolean(value.metadata_supported),
    config_scope: typeof value.config_scope === "string" ? value.config_scope : "none",
    enabled:
      typeof value.enabled === "boolean"
        ? value.enabled
        : value.enabled === null
          ? null
          : undefined,
    config:
      value.config && typeof value.config === "object" && !Array.isArray(value.config)
        ? value.config as Record<string, unknown>
        : {},
    permission_summary: normalizeExtensionPermissionSummary(value.permission_summary),
    approval_profile: normalizeExtensionApprovalProfile(value.approval_profile),
    connector_summary: normalizeExtensionConnectorSummary(value.connector_summary),
    lifecycle: normalizeExtensionLifecycle(value.lifecycle),
    lifecycle_receipt_id: typeof value.lifecycle_receipt_id === "string" ? value.lifecycle_receipt_id : null,
    rollback_receipt_id: typeof value.rollback_receipt_id === "string" ? value.rollback_receipt_id : null,
    rollback_receipt_path: typeof value.rollback_receipt_path === "string" ? value.rollback_receipt_path : null,
    rollback_ready: typeof value.rollback_ready === "boolean" ? value.rollback_ready : undefined,
    review_state: typeof value.review_state === "string" ? value.review_state : null,
    revocation_state: typeof value.revocation_state === "string" ? value.revocation_state : null,
    provenance:
      value.provenance && typeof value.provenance === "object" && !Array.isArray(value.provenance)
        ? value.provenance as Record<string, unknown>
        : null,
    contributions,
    studio_files: studioFiles,
  };
}

export function normalizeExtensionPackagesPayload(payload: unknown): ExtensionPackageInfo[] {
  if (
    !payload
    || typeof payload !== "object"
    || !Array.isArray((payload as { extensions?: unknown }).extensions)
  ) {
    return [];
  }
  return ((payload as { extensions?: unknown }).extensions as unknown[]).flatMap((entry) => (
    entry && typeof entry === "object" && !Array.isArray(entry)
      ? [normalizeExtensionPackage(entry as Record<string, unknown>)].filter(Boolean) as ExtensionPackageInfo[]
      : []
  ));
}

export function normalizeExtensionLifecycleApprovalDetail(payload: unknown): ExtensionLifecycleApprovalDetail | null {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    return null;
  }
  const detail = (payload as { detail?: unknown }).detail;
  if (!detail || typeof detail !== "object" || Array.isArray(detail)) {
    return null;
  }
  const detailRecord = detail as Record<string, unknown>;
  const type = typeof detailRecord.type === "string" ? detailRecord.type : "";
  if (type !== "approval_required") {
    return null;
  }
  const approvalId = typeof detailRecord.approval_id === "string" ? detailRecord.approval_id : "";
  const toolName = typeof detailRecord.tool_name === "string" ? detailRecord.tool_name : "extension_lifecycle";
  const riskLevel = typeof detailRecord.risk_level === "string" ? detailRecord.risk_level : "high";
  const message = typeof detailRecord.message === "string" ? detailRecord.message : "Approval required before retrying the extension action.";
  return {
    type: "approval_required",
    approval_id: approvalId,
    tool_name: toolName,
    risk_level: riskLevel,
    message,
  };
}

export function buildExtensionStudioDraft(entity: OperatorEntity): string {
  const filePath = typeof entity.details.file_path === "string" ? entity.details.file_path : "";
  const requiresTools = Array.isArray(entity.details.requires_tools)
    ? entity.details.requires_tools.filter((item): item is string => typeof item === "string")
    : [];
  const missingTools = Array.isArray(entity.details.missing_tools)
    ? entity.details.missing_tools.filter((item): item is string => typeof item === "string")
    : [];
  const missingSkills = Array.isArray(entity.details.missing_skills)
    ? entity.details.missing_skills.filter((item): item is string => typeof item === "string")
    : [];

  if (entity.entityType === "workflow_definition") {
    return [
      filePath
        ? `Open "${filePath}" and update workflow "${entity.name}".`
        : `Update workflow "${entity.name}".`,
      "Validation focus: keep requires.tools aligned with every step tool, preserve input schema clarity, and keep execution boundaries/risk truthful.",
      missingTools.length || missingSkills.length
        ? `Current blockers: ${[
          missingTools.length ? `tools ${missingTools.join(", ")}` : "",
          missingSkills.length ? `skills ${missingSkills.join(", ")}` : "",
        ].filter(Boolean).join(" · ")}.`
        : "Current runtime blockers: none detected from the latest workspace snapshot.",
      "After editing, reload workflows and review diagnostics plus capability preflight before rerunning.",
    ].join("\n");
  }

  if (entity.entityType === "skill") {
    return [
      filePath
        ? `Open "${filePath}" and update skill "${entity.name}".`
        : `Update skill "${entity.name}".`,
      requiresTools.length
        ? `Keep tool assumptions aligned with runtime availability: ${requiresTools.join(", ")}.`
        : "This skill has no declared tool requirements today.",
      "After editing, reload skills and verify the skill remains available in the live capability surface.",
    ].join("\n");
  }

  const url = typeof entity.details.url === "string" ? entity.details.url : "";
  const description = typeof entity.details.description === "string" ? entity.details.description : "";
  return [
    `Review MCP server "${entity.name}" configuration.`,
    url ? `Current URL: ${url}` : "No URL configured.",
    description ? `Description: ${description}` : "No description configured.",
    "Validate auth hints, headers, and connectivity before enabling or rerunning dependent workflows.",
  ].join("\n");
}
