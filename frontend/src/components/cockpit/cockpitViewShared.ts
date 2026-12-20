import { isCoachActive } from "../../lib/coachRuntime";
// Helpers shared by CockpitView and the windows split out of it (#1368).
// Moved verbatim from CockpitView.tsx; see that file for the cockpit itself.
import { normalizeModelFabricRuntime } from "../../lib/modelFabric";
import { SERAPH_BUILD_ID } from "../../config/release";
import type { WorkflowInfo } from "../settings/workflowDraft";
import type { ArtifactRecord, WorkflowEffectReceiptRecord, WorkflowRunRecord, WorkflowStepRecord, WorkflowTimelineEntry } from "./inspector";
import type { CapabilityAction, ExtensionCapabilityContract, ExtensionCompatibilityInfo, ExtensionDiagnosticsSummary, ExtensionPackageInfo, McpServerInfo, OperatorEntity, PendingApproval, RuntimeInferenceReadiness, RuntimeStatus, SkillInfo } from "./cockpitViewTypes";

export function approvalHasLocalHostPermission(value: Record<string, unknown> | null | undefined): boolean {
  if (!value) return false;
  const required = value.required_permissions;
  if (Array.isArray(required) && required.some((item) => item === "local_host_execution")) return true;
  return ["approval_context", "permissions", "sandbox"].some((key) => {
    const nested = value[key];
    return nested && typeof nested === "object" && !Array.isArray(nested)
      ? approvalHasLocalHostPermission(nested as Record<string, unknown>)
      : false;
  });
}

export function isLocalHostExecutionApproval(approval: PendingApproval | null | undefined): boolean {
  if (!approval) return false;
  return approval.local_host_execution_required === true
    || approval.required_permissions?.includes("local_host_execution") === true
    || approvalHasLocalHostPermission(approval.permissions)
    || approvalHasLocalHostPermission(approval.approval_scope)
    || approvalHasLocalHostPermission(approval.approval_context);
}

export function approvalActionLabel(approval: PendingApproval | null | undefined): string {
  return isLocalHostExecutionApproval(approval) ? "Approve local tests on this host" : "Approve";
}

export function formatAge(value: number | string): string {
  const timestamp = typeof value === "number" ? value : new Date(value).getTime();
  const deltaSeconds = Math.max(0, Math.floor((Date.now() - timestamp) / 1000));
  if (deltaSeconds < 60) return `${deltaSeconds}s`;
  const deltaMinutes = Math.floor(deltaSeconds / 60);
  if (deltaMinutes < 60) return `${deltaMinutes}m`;
  const deltaHours = Math.floor(deltaMinutes / 60);
  return `${deltaHours}h`;
}

export function formatContinuityLabel(value: string | null | undefined): string {
  return (value || "unknown").replace(/_/g, " ");
}

export function formatOperatorMode(value: string): string {
  return value.replace(/_/g, " ");
}

export function formatExtensionCompatibilityLabel(value: ExtensionCompatibilityInfo | null | undefined): string | null {
  if (!value) return null;
  const requirement = value.seraph.trim();
  const current = value.current_version?.trim();
  const status = value.compatible === false ? "incompatible" : value.compatible === true ? "compatible" : null;
  return [status, requirement ? `Seraph ${requirement}` : null, current ? `current ${current}` : null]
    .filter(Boolean)
    .join(" · ");
}

export function formatExtensionDiagnosticsSummary(value: ExtensionDiagnosticsSummary | null | undefined): string | null {
  if (!value) return null;
  const parts = [
    value.issue_count > 0 ? `${value.issue_count} doctor ${value.issue_count === 1 ? "issue" : "issues"}` : null,
    value.load_error_count > 0 ? `${value.load_error_count} load ${value.load_error_count === 1 ? "error" : "errors"}` : null,
    value.degraded_contribution_count > 0
      ? `${value.degraded_contribution_count} degraded ${value.degraded_contribution_count === 1 ? "surface" : "surfaces"}`
      : null,
    value.degraded_connector_count > 0
      ? `${value.degraded_connector_count} degraded ${value.degraded_connector_count === 1 ? "connector" : "connectors"}`
      : null,
  ].filter(Boolean);
  if (parts.length === 0) {
    if ((value.state_counts.catalog ?? 0) > 0) return "catalog only · no doctor or load errors";
    return "ready · no doctor or load errors";
  }
  return parts.join(" · ");
}

export function activitySpendBucketLabel(value: string): string {
  return value.replace(/[_-]+/g, " ");
}

export function readContractDeclaredList(
  contract: ExtensionCapabilityContract | null | undefined,
  field: "data_access" | "audit_events" | "execution_boundaries",
): string[] {
  const value = contract?.permissions?.declared?.[field];
  return Array.isArray(value) ? value.filter((entry): entry is string => typeof entry === "string" && entry.length > 0) : [];
}

export function readContractMutationRights(contract: ExtensionCapabilityContract | null | undefined): string[] {
  const declared = contract?.permissions?.declared?.mutation_rights;
  if (Array.isArray(declared)) {
    return declared.filter((entry): entry is string => typeof entry === "string" && entry.length > 0);
  }
  if (declared && typeof declared === "object") {
    return Object.entries(declared)
      .filter(([, enabled]) => enabled === true)
      .map(([name]) => name);
  }
  const derived = contract?.mutation_rights;
  if (derived && typeof derived === "object") {
    return Object.entries(derived)
      .filter(([, enabled]) => enabled === true)
      .map(([name]) => name);
  }
  return [];
}

export function formatExtensionContractSummary(extensionPackage: ExtensionPackageInfo): string | null {
  const contributionsWithContracts = extensionPackage.contributions.filter((item) => item.capability_contract);
  if (!contributionsWithContracts.length) return null;
  const dataAccess = Array.from(new Set(
    contributionsWithContracts.flatMap((item) => readContractDeclaredList(item.capability_contract, "data_access")),
  ));
  const mutationRights = Array.from(new Set(
    contributionsWithContracts.flatMap((item) => readContractMutationRights(item.capability_contract)),
  ));
  const parts = [`${contributionsWithContracts.length}/${extensionPackage.contributions.length} contracts`];
  if (dataAccess.length) {
    parts.push(`${dataAccess.slice(0, 2).map(activitySpendBucketLabel).join(", ")} data`);
  }
  if (mutationRights.length) {
    parts.push(`${mutationRights.slice(0, 2).map(activitySpendBucketLabel).join(", ")} mutation`);
  }
  return parts.join(" · ");
}

export function readActionList(value: unknown): CapabilityAction[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item) => {
    if (!item || typeof item !== "object" || Array.isArray(item)) return [];
    const record = item as Record<string, unknown>;
    if (typeof record.type !== "string" || typeof record.label !== "string") return [];
    return [{
      ...record,
      type: record.type,
      label: record.label,
    } as CapabilityAction];
  });
}

export function shortIdentifier(value: string | null | undefined, size = 8): string | null {
  if (!value) return null;
  return value.length > size ? value.slice(0, size) : value;
}

export function buildWorkflowDefinitionEntity(workflow: WorkflowInfo): OperatorEntity {
  return {
    entityType: "workflow_definition",
    name: workflow.name,
    meta: `${workflow.risk_level} risk · ${workflow.availability ?? (workflow.is_available === false ? "blocked" : "ready")}`,
    summary: workflow.description,
    details: {
      file_path: workflow.file_path,
      source: workflow.source,
      extension_id: workflow.extension_id ?? null,
      tool_name: workflow.tool_name,
      enabled: workflow.enabled,
      user_invocable: workflow.user_invocable,
      inputs: workflow.inputs,
      requires_tools: workflow.requires_tools,
      requires_skills: workflow.requires_skills,
      missing_tools: workflow.missing_tools ?? [],
      missing_skills: workflow.missing_skills ?? [],
      execution_boundaries: workflow.execution_boundaries,
      approval_behavior: workflow.approval_behavior,
      risk_level: workflow.risk_level,
      availability: workflow.availability ?? (workflow.is_available === false ? "blocked" : "ready"),
      recommended_actions: workflow.recommended_actions ?? [],
    },
  };
}

export function buildSkillEntity(skill: SkillInfo): OperatorEntity {
  return {
    entityType: "skill",
    name: skill.name,
    meta: skill.availability ?? (skill.enabled ? "ready" : "disabled"),
    summary: skill.description ?? "Skill capability",
    details: {
      enabled: skill.enabled,
      user_invocable: skill.user_invocable ?? false,
      file_path: skill.file_path ?? "",
      source: skill.source,
      extension_id: skill.extension_id ?? null,
      requires_tools: skill.requires_tools ?? [],
      missing_tools: skill.missing_tools ?? [],
      recommended_actions: skill.recommended_actions ?? [],
      availability: skill.availability ?? (skill.enabled ? "ready" : "disabled"),
    },
  };
}

export function buildMcpEntity(server: McpServerInfo): OperatorEntity {
  return {
    entityType: "mcp",
    name: server.name,
    meta: server.status ?? "unknown",
    summary: server.description || server.url || "MCP server",
    details: {
      availability: server.availability ?? "unknown",
      blocked_reason: server.blocked_reason ?? "none",
      tool_count: server.tool_count ?? 0,
      url: server.url ?? "",
      description: server.description ?? "",
      headers: server.headers ?? null,
      auth_hint: server.auth_hint ?? "",
      status_message: server.status_message ?? "",
      enabled: server.enabled,
      source: server.source ?? "manual",
      extension_id: server.extension_id ?? null,
      extension_reference: server.extension_reference ?? null,
      extension_display_name: server.extension_display_name ?? null,
      has_headers: server.has_headers ?? false,
      recommended_actions: server.recommended_actions ?? [],
    },
  };
}

export function buildExtensionManifestEntity(extension: ExtensionPackageInfo): OperatorEntity {
  return {
    entityType: "extension_manifest",
    name: extension.display_name,
    meta: `${extension.location} · ${extension.trust} · ${extension.version ?? "unknown version"}`,
    summary: extension.summary || extension.description || "Extension package manifest",
    details: {
      extension_id: extension.id,
      kind: extension.kind,
      trust: extension.trust,
      location: extension.location,
      status: extension.status,
      version: extension.version ?? "",
      compatibility: extension.compatibility ?? null,
      publisher: extension.publisher ?? null,
      file_path: "manifest.yaml",
      studio_reference: "manifest.yaml",
      save_supported: extension.location === "workspace",
      validation_supported: true,
      issues: extension.issues,
      load_errors: extension.load_errors,
      toggle_targets: extension.toggle_targets,
      toggleable_contribution_types: extension.toggleable_contribution_types,
      passive_contribution_types: extension.passive_contribution_types,
      enable_supported: extension.enable_supported,
      disable_supported: extension.disable_supported,
      removable: extension.removable,
      enabled_scope: extension.enabled_scope,
      configurable: extension.configurable,
      metadata_supported: extension.metadata_supported,
      config_scope: extension.config_scope,
      enabled: extension.enabled ?? null,
      config: extension.config,
      permission_summary: extension.permission_summary ?? null,
      approval_profile: extension.approval_profile ?? null,
      connector_summary: extension.connector_summary ?? null,
      capability_contract_summary: formatExtensionContractSummary(extension),
      contributions: extension.contributions,
    },
  };
}

export function workflowStepSummary(step: WorkflowStepRecord): string {
  const parts = [
    `${step.id} ${step.status}`,
    step.durationMs ? `${step.durationMs}ms` : null,
    step.resultSummary,
    step.errorSummary,
    step.recoveryHint,
  ].filter((part): part is string => typeof part === "string" && part.trim().length > 0);
  return parts.join(" · ");
}

export function normalizeWorkflowRun(value: Record<string, unknown>): WorkflowRunRecord {
  const normalizedStepRecords: WorkflowStepRecord[] | undefined = Array.isArray(value.step_records)
    ? value.step_records.reduce<WorkflowStepRecord[]>((records, entry) => {
      if (!entry || typeof entry !== "object" || Array.isArray(entry)) return records;
      const record = entry as Record<string, unknown>;
      if (
        typeof record.id !== "string"
        || typeof record.index !== "number"
        || typeof record.tool !== "string"
        || typeof record.status !== "string"
      ) {
        return records;
      }
      records.push({
        id: record.id,
        index: record.index,
        tool: record.tool,
        status: record.status,
        argumentKeys: Array.isArray(record.argument_keys)
          ? record.argument_keys.filter((item): item is string => typeof item === "string")
          : [],
        artifactPaths: Array.isArray(record.artifact_paths)
          ? record.artifact_paths.filter((item): item is string => typeof item === "string")
          : [],
        resultSummary: typeof record.result_summary === "string" ? record.result_summary : null,
        errorKind: typeof record.error_kind === "string" ? record.error_kind : null,
        errorSummary: typeof record.error_summary === "string" ? record.error_summary : null,
        startedAt: typeof record.started_at === "string" ? record.started_at : null,
        completedAt: typeof record.completed_at === "string" ? record.completed_at : null,
        durationMs: typeof record.duration_ms === "number" ? record.duration_ms : null,
        recoveryActions: Array.isArray(record.recovery_actions)
          ? record.recovery_actions.filter(
              (item): item is Record<string, unknown> => !!item && typeof item === "object" && !Array.isArray(item),
            )
          : undefined,
        recoveryHint: typeof record.recovery_hint === "string" ? record.recovery_hint : null,
        isRecoverable: typeof record.is_recoverable === "boolean" ? record.is_recoverable : undefined,
      });
      return records;
    }, [])
    : undefined;

  const normalizedTimeline: WorkflowTimelineEntry[] | undefined = Array.isArray(value.timeline)
    ? value.timeline.reduce<WorkflowTimelineEntry[]>((entries, entry) => {
      if (!entry || typeof entry !== "object" || Array.isArray(entry)) return entries;
      const record = entry as Record<string, unknown>;
      if (typeof record.kind !== "string" || typeof record.at !== "string" || typeof record.summary !== "string") {
        return entries;
      }
      entries.push({
        kind: record.kind,
        at: record.at,
        summary: record.summary,
        stepId: typeof record.step_id === "string" ? record.step_id : null,
        stepTool: typeof record.step_tool === "string" ? record.step_tool : null,
        resultSummary: typeof record.result_summary === "string" ? record.result_summary : null,
        errorKind: typeof record.error_kind === "string" ? record.error_kind : null,
        errorSummary: typeof record.error_summary === "string" ? record.error_summary : null,
        durationMs: typeof record.duration_ms === "number" ? record.duration_ms : null,
      });
      return entries;
    }, [])
    : undefined;
  const resumePlanRecord = value.resume_plan && typeof value.resume_plan === "object" && !Array.isArray(value.resume_plan)
    ? value.resume_plan as Record<string, unknown>
    : null;
  const actionHandleValue = value.action_handle ?? resumePlanRecord?.action_handle;
  const actionHandle = actionHandleValue && typeof actionHandleValue === "object" && !Array.isArray(actionHandleValue)
    ? actionHandleValue as Record<string, unknown>
    : null;
  const workflowArguments = value.arguments && typeof value.arguments === "object" && !Array.isArray(value.arguments)
    ? value.arguments as Record<string, unknown>
    : null;
  const workflowMetadata = value.metadata && typeof value.metadata === "object" && !Array.isArray(value.metadata)
    ? value.metadata as Record<string, unknown>
    : null;
  const workflowDurableMetadata = workflowMetadata?.durable_job
    && typeof workflowMetadata.durable_job === "object"
    && !Array.isArray(workflowMetadata.durable_job)
    ? workflowMetadata.durable_job as Record<string, unknown>
    : null;
  const workflowIdentitySources = [value, workflowMetadata, workflowDurableMetadata, workflowArguments];
  const readIdentityText = (...keys: string[]): string | null => {
    for (const source of workflowIdentitySources) {
      for (const key of keys) {
        const candidate = source?.[key];
        if (typeof candidate === "string" && candidate.trim()) return candidate.trim();
      }
    }
    return null;
  };
  const readIdentityRevision = (...keys: string[]): number | null => {
    for (const source of workflowIdentitySources) {
      for (const key of keys) {
        const candidate = source?.[key];
        if (typeof candidate === "number" && Number.isInteger(candidate) && candidate >= 1) return candidate;
      }
    }
    return null;
  };
  const workflowGoalId = readIdentityText("goal_id", "goalId");
  const workflowGoalRevision = readIdentityRevision("goal_revision", "goalRevision");
  const workflowPlanRevision = readIdentityRevision("plan_revision", "planRevision");
  const workflowCriterionId = readIdentityText("criterion_id", "criterionId");
  const workflowCandidateId = readIdentityText("candidate_id", "candidateId");
  const workflowRunId = typeof value.run_identity === "string" && value.run_identity.trim()
    ? value.run_identity.trim()
    : typeof value.id === "string" && value.id.trim()
      ? value.id.trim()
      : null;
  const workflowSessionId = typeof value.session_id === "string" && value.session_id.trim()
    ? value.session_id.trim()
    : null;
  const workflowArtifacts: ArtifactRecord[] = Array.isArray(value.artifact_registry)
    ? value.artifact_registry.reduce<ArtifactRecord[]>((records, entry) => {
        if (!entry || typeof entry !== "object" || Array.isArray(entry)) return records;
        const record = entry as Record<string, unknown>;
        const id = typeof record.artifact_id === "string" ? record.artifact_id : null;
        const filePath = typeof record.file_path === "string" ? record.file_path : null;
        const entrySessionId = typeof record.session_id === "string" ? record.session_id : workflowSessionId;
        const entryRunId = typeof record.run_id === "string" ? record.run_id : workflowRunId;
        if (
          !id
          || !filePath
          || !workflowSessionId
          || !workflowRunId
          || entrySessionId !== workflowSessionId
          || entryRunId !== workflowRunId
        ) return records;
        const digest = typeof record.content_sha256 === "string" && /^[a-f0-9]{64}$/i.test(record.content_sha256)
          ? record.content_sha256.toLowerCase()
          : null;
        records.push({
          id,
          source: "workflow artifact registry",
          filePath,
          sessionId: workflowSessionId,
          createdAt: typeof value.updated_at === "string" ? value.updated_at : String(value.started_at ?? ""),
          summary: `Artifact receipt for ${String(value.workflow_name ?? value.tool_name ?? "workflow")}`,
          artifactType: typeof record.artifact_type === "string" ? record.artifact_type : "workspace_file",
          producer: typeof record.producer === "string" ? record.producer : null,
          runId: workflowRunId,
          contentSha256: digest,
          sizeBytes: typeof record.size_bytes === "number" && Number.isSafeInteger(record.size_bytes) && record.size_bytes >= 0
            ? record.size_bytes
            : null,
        });
        return records;
      }, [])
    : [];
  const typedReceipts = value.typed_receipts && typeof value.typed_receipts === "object" && !Array.isArray(value.typed_receipts)
    ? value.typed_receipts as Record<string, unknown>
    : null;
  const durableReceipts = value.durable_receipts && typeof value.durable_receipts === "object" && !Array.isArray(value.durable_receipts)
    ? value.durable_receipts as Record<string, unknown>
    : null;
  const rawEffects = Array.isArray(value.effect_receipts)
    ? value.effect_receipts
    : Array.isArray(durableReceipts?.effects)
      ? durableReceipts.effects
      : Array.isArray(typedReceipts?.effects)
        ? typedReceipts.effects
        : [];
  const workflowEffectReceipts: WorkflowEffectReceiptRecord[] = rawEffects.reduce<WorkflowEffectReceiptRecord[]>((receipts, entry) => {
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) return receipts;
    const record = entry as Record<string, unknown>;
    const text = (key: string) => typeof record[key] === "string" ? record[key] as string : null;
    const integer = (key: string) => typeof record[key] === "number" && Number.isSafeInteger(record[key]) && Number(record[key]) >= 0
      ? Number(record[key])
      : undefined;
    receipts.push({
      receiptKind: text("receipt_kind"),
      effectType: text("effect_type"),
      artifactId: text("artifact_id"),
      childJobId: text("child_job_id"),
      targetPath: text("target_path"),
      status: text("status"),
      safe: typeof record.safe === "boolean" ? record.safe : undefined,
      reconciled: typeof record.reconciled === "boolean" ? record.reconciled : undefined,
      reconciliationStatus: text("reconciliation_status"),
      exists: typeof record.exists === "boolean" ? record.exists : undefined,
      operatorVisible: typeof record.operator_visible === "boolean" ? record.operator_visible : undefined,
      recordedAt: text("recorded_at"),
      observedAt: text("observed_at"),
      fencingToken: integer("fencing_token"),
      sizeBytes: integer("size_bytes"),
      artifactIdDigest: text("artifact_id_digest"),
      effectIdDigest: text("effect_id_digest"),
      stateDigest: text("state_digest"),
      contentSha256: text("content_sha256"),
      targetDigest: text("target_digest"),
      readbackDigest: text("readback_digest"),
    });
    return receipts;
  }, []);

  return {
    id: String(value.id ?? ""),
    toolName: String(value.tool_name ?? ""),
    workflowName: String(value.workflow_name ?? value.tool_name ?? ""),
    sessionId: typeof value.session_id === "string" ? value.session_id : null,
    goalId: workflowGoalId,
    goalRevision: workflowGoalRevision,
    criterionId: workflowCriterionId,
    planRevision: workflowPlanRevision,
    candidateId: workflowCandidateId,
    status: (value.status as WorkflowRunRecord["status"]) ?? "running",
    startedAt: String(value.started_at ?? value.updated_at ?? ""),
    updatedAt: String(value.updated_at ?? value.started_at ?? ""),
    summary: String(value.summary ?? ""),
    stepTools: Array.isArray(value.step_tools) ? value.step_tools.filter((item): item is string => typeof item === "string") : [],
    stepRecords: normalizedStepRecords,
    artifactPaths: Array.isArray(value.artifact_paths) ? value.artifact_paths.filter((item): item is string => typeof item === "string") : [],
    continuedErrorSteps: Array.isArray(value.continued_error_steps)
      ? value.continued_error_steps.filter((item): item is string => typeof item === "string")
      : [],
    arguments: value.arguments && typeof value.arguments === "object" && !Array.isArray(value.arguments)
      ? (value.arguments as Record<string, unknown>)
      : undefined,
    artifacts: workflowArtifacts,
    effectReceipts: workflowEffectReceipts,
    riskLevel: typeof value.risk_level === "string" ? value.risk_level : undefined,
    executionBoundaries: Array.isArray(value.execution_boundaries)
      ? value.execution_boundaries.filter((item): item is string => typeof item === "string")
      : undefined,
    acceptsSecretRefs: typeof value.accepts_secret_refs === "boolean" ? value.accepts_secret_refs : undefined,
    pendingApprovalCount: typeof value.pending_approval_count === "number" ? value.pending_approval_count : undefined,
    pendingApprovalIds: Array.isArray(value.pending_approval_ids)
      ? value.pending_approval_ids.filter((item): item is string => typeof item === "string")
      : undefined,
    pendingApprovals: Array.isArray(value.pending_approvals)
      ? value.pending_approvals.reduce<NonNullable<WorkflowRunRecord["pendingApprovals"]>>((entries, entry) => {
          if (!entry || typeof entry !== "object" || Array.isArray(entry)) return entries;
          const record = entry as Record<string, unknown>;
          if (
            typeof record.id !== "string"
            || typeof record.summary !== "string"
            || typeof record.created_at !== "string"
          ) {
            return entries;
          }
          entries.push({
            id: record.id,
            summary: record.summary,
            riskLevel: typeof record.risk_level === "string" ? record.risk_level : undefined,
            createdAt: record.created_at,
            threadId: typeof record.thread_id === "string" ? record.thread_id : null,
            threadLabel: typeof record.thread_label === "string" ? record.thread_label : null,
            resumeMessage: typeof record.resume_message === "string" ? record.resume_message : null,
            approvalConversationId: typeof (record.approval_conversation_id ?? record.conversation_id) === "string"
              ? String(record.approval_conversation_id ?? record.conversation_id)
              : null,
            approvalOwnerPrincipalId: typeof (record.approval_owner_principal_id ?? record.owner_principal_id) === "string"
              ? String(record.approval_owner_principal_id ?? record.owner_principal_id)
              : null,
            approvalOwnerOperatorSessionId: typeof (record.approval_owner_operator_session_id ?? record.operator_session_id) === "string"
              ? String(record.approval_owner_operator_session_id ?? record.operator_session_id)
              : null,
            approvalOwnerSource: typeof (record.approval_owner_source ?? record.approval_source) === "string"
              ? String(record.approval_owner_source ?? record.approval_source)
              : null,
            approvalOwnerExpiresAt: typeof record.approval_owner_expires_at === "string"
              || (typeof record.approval_owner_expires_at === "number" && Number.isFinite(record.approval_owner_expires_at))
              ? record.approval_owner_expires_at
              : null,
            approvalExpiresAt: typeof record.approval_expires_at === "string"
              || (typeof record.approval_expires_at === "number" && Number.isFinite(record.approval_expires_at))
              ? record.approval_expires_at
              : null,
            decisionExpiresAt: typeof record.decision_expires_at === "string"
              || (typeof record.decision_expires_at === "number" && Number.isFinite(record.decision_expires_at))
              ? record.decision_expires_at
              : null,
            expiresAt: typeof record.expires_at === "string"
              || (typeof record.expires_at === "number" && Number.isFinite(record.expires_at))
              ? record.expires_at
              : null,
            approvalScope: record.approval_scope && typeof record.approval_scope === "object" && !Array.isArray(record.approval_scope)
              ? record.approval_scope as Record<string, unknown>
              : null,
            approvalContext: record.approval_context && typeof record.approval_context === "object" && !Array.isArray(record.approval_context)
              ? record.approval_context as Record<string, unknown>
              : null,
            workflowId: typeof (record.workflow_id ?? record.run_identity) === "string"
              ? String(record.workflow_id ?? record.run_identity)
              : null,
            goalId: typeof record.goal_id === "string" ? record.goal_id : null,
            goalRevision: typeof record.goal_revision === "number" && Number.isInteger(record.goal_revision) ? record.goal_revision : null,
            criterionId: typeof record.criterion_id === "string" ? record.criterion_id : null,
            planRevision: typeof record.plan_revision === "number" && Number.isInteger(record.plan_revision) ? record.plan_revision : null,
            candidateId: typeof record.candidate_id === "string" ? record.candidate_id : null,
            approvalReceipt: record.approval_receipt && typeof record.approval_receipt === "object" && !Array.isArray(record.approval_receipt)
              ? record.approval_receipt as Record<string, unknown>
              : null,
          });
          return entries;
        }, [])
      : undefined,
    threadId: typeof value.thread_id === "string" ? value.thread_id : null,
    threadLabel: typeof value.thread_label === "string" ? value.thread_label : null,
    threadSource: typeof value.thread_source === "string" ? value.thread_source : null,
    replayAllowed: typeof value.replay_allowed === "boolean" ? value.replay_allowed : undefined,
    replayBlockReason: typeof value.replay_block_reason === "string" ? value.replay_block_reason : null,
    replayDraft: typeof value.replay_draft === "string" ? value.replay_draft : null,
    replayInputs:
      value.replay_inputs && typeof value.replay_inputs === "object" && !Array.isArray(value.replay_inputs)
        ? (value.replay_inputs as Record<string, unknown>)
        : undefined,
    parameterSchema:
      value.parameter_schema && typeof value.parameter_schema === "object" && !Array.isArray(value.parameter_schema)
        ? (value.parameter_schema as Record<string, unknown>)
        : undefined,
    replayRecommendedActions: Array.isArray(value.replay_recommended_actions)
      ? value.replay_recommended_actions.filter(
          (item): item is Record<string, unknown> => !!item && typeof item === "object" && !Array.isArray(item),
        )
      : undefined,
    availability: typeof value.availability === "string" ? value.availability : null,
    resumeFromStep: typeof value.resume_from_step === "string" ? value.resume_from_step : null,
    resumeCheckpointLabel:
      typeof value.resume_checkpoint_label === "string" ? value.resume_checkpoint_label : null,
    threadContinueMessage:
      typeof value.thread_continue_message === "string" ? value.thread_continue_message : null,
    approvalRecoveryMessage:
      typeof value.approval_recovery_message === "string"
        ? value.approval_recovery_message
        : null,
    runFingerprint: typeof value.run_fingerprint === "string" ? value.run_fingerprint : null,
    runIdentity: typeof value.run_identity === "string" ? value.run_identity : null,
    parentRunIdentity:
      typeof value.parent_run_identity === "string" ? value.parent_run_identity : null,
    rootRunIdentity:
      typeof value.root_run_identity === "string" ? value.root_run_identity : null,
    branchKind: typeof value.branch_kind === "string" ? value.branch_kind : null,
    branchDepth: typeof value.branch_depth === "number" ? value.branch_depth : null,
    isBranchRun: typeof value.is_branch_run === "boolean" ? value.is_branch_run : undefined,
    retryFromStepDraft:
      typeof value.retry_from_step_draft === "string" ? value.retry_from_step_draft : null,
    checkpointContextAvailable:
      typeof value.checkpoint_context_available === "boolean"
        ? value.checkpoint_context_available
        : undefined,
    checkpointCandidates: Array.isArray(value.checkpoint_candidates)
      ? value.checkpoint_candidates.filter(
          (item): item is Record<string, unknown> => !!item && typeof item === "object" && !Array.isArray(item),
        )
      : undefined,
    resumePlan:
      resumePlanRecord
        ? resumePlanRecord
        : null,
    actionHandle,
    timeline: normalizedTimeline,
  };
}

export function formatUsd(value: number | null | undefined): string | null {
  if (typeof value !== "number" || Number.isNaN(value) || value <= 0) return null;
  if (value >= 1) return `$${value.toFixed(2)}`;
  if (value >= 0.01) return `$${value.toFixed(3)}`;
  return `$${value.toFixed(4)}`;
}

export function canOpenLedgerThread(
  threadId: string | null | undefined,
  activeSessionId: string | null,
  knownSessionIds: Set<string>,
): boolean {
  if (!threadId) return false;
  if (activeSessionId === threadId) return false;
  return knownSessionIds.has(threadId);
}

export const RUNTIME_RECEIPT_STORAGE_KEY = "seraph.cockpit.runtimeReceipt.v1";

export function normalizeRuntimeStatus(value: unknown): RuntimeStatus | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const record = value as Record<string, unknown>;
  const provider = typeof record.provider === "string" ? record.provider.trim() : "";
  const model = typeof record.model === "string" ? record.model.trim() : "";
  const modelLabel = typeof record.model_label === "string" ? record.model_label.trim() : "";
  const effectiveRuntime = normalizeEffectiveRuntime(record.effective_runtime);
  if (!provider || (!model && !modelLabel)) return null;
  return {
    version: typeof record.version === "string" ? record.version : "",
    build_id: typeof record.build_id === "string" ? record.build_id : SERAPH_BUILD_ID,
    provider,
    model: model || modelLabel,
    model_label: modelLabel || model,
    api_base: typeof record.api_base === "string" ? record.api_base : undefined,
    effective_runtime: effectiveRuntime ?? undefined,
    model_fabric: normalizeModelFabricRuntime(record.model_fabric) ?? undefined,
    coach_active: isCoachActive(record.capability_runtime),
    timezone: typeof record.timezone === "string" ? record.timezone : undefined,
    llm_logging_enabled: typeof record.llm_logging_enabled === "boolean" ? record.llm_logging_enabled : undefined,
  };
}

export function normalizeEffectiveRuntime(value: unknown): RuntimeStatus["effective_runtime"] | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const record = value as Record<string, unknown>;
  const inferenceReadiness = normalizeRuntimeInferenceReadiness(record.inference_readiness);
  return {
    runtime_path: typeof record.runtime_path === "string" ? record.runtime_path : undefined,
    active_profile: typeof record.active_profile === "string" ? record.active_profile : undefined,
    provider: typeof record.provider === "string" ? record.provider : undefined,
    provider_label: typeof record.provider_label === "string" ? record.provider_label : undefined,
    model: typeof record.model === "string" ? record.model : undefined,
    model_label: typeof record.model_label === "string" ? record.model_label : undefined,
    mode: typeof record.mode === "string" ? record.mode : undefined,
    route_label: typeof record.route_label === "string" ? record.route_label : undefined,
    summary_label: typeof record.summary_label === "string" ? record.summary_label : undefined,
    api_base: typeof record.api_base === "string" ? record.api_base : undefined,
    vlm_base_url: typeof record.vlm_base_url === "string" ? record.vlm_base_url : undefined,
    vlm_backend_url: typeof record.vlm_backend_url === "string" ? record.vlm_backend_url : undefined,
    vlm_configured: typeof record.vlm_configured === "boolean" ? record.vlm_configured : undefined,
    queue_status_endpoint: typeof record.queue_status_endpoint === "string" ? record.queue_status_endpoint : undefined,
    health_endpoint: typeof record.health_endpoint === "string" ? record.health_endpoint : undefined,
    backend_health_endpoint: typeof record.backend_health_endpoint === "string" ? record.backend_health_endpoint : undefined,
    inference_ready: typeof record.inference_ready === "boolean" ? record.inference_ready : undefined,
    inference_readiness: inferenceReadiness ?? undefined,
    legacy_local_route_blocked: typeof record.legacy_local_route_blocked === "boolean"
      ? record.legacy_local_route_blocked
      : undefined,
  };
}

export function normalizeRuntimeInferenceReadiness(value: unknown): RuntimeInferenceReadiness | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const record = value as Record<string, unknown>;
  return {
    status: typeof record.status === "string" ? record.status : undefined,
    reasons: Array.isArray(record.reasons)
      ? record.reasons.filter((reason): reason is string => typeof reason === "string")
      : undefined,
    provider: typeof record.provider === "string" ? record.provider : undefined,
    active_only: typeof record.active_only === "boolean" ? record.active_only : undefined,
    cloud_egress: typeof record.cloud_egress === "string" ? record.cloud_egress : undefined,
    cloud_consent: typeof record.cloud_consent === "boolean" ? record.cloud_consent : undefined,
    profile_id: typeof record.profile_id === "string" ? record.profile_id : record.profile_id === null ? null : undefined,
  };
}

export function storeRuntimeReceipt(status: RuntimeStatus) {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(RUNTIME_RECEIPT_STORAGE_KEY, JSON.stringify(status));
  } catch {
    // Best-effort retention only; cockpit runtime truth still comes from live APIs.
  }
}

export function workflowResumeDetails(workflow: WorkflowRunRecord): string[] {
  const details: string[] = [];
  if (workflow.runIdentity) details.push(`run ${shortIdentifier(workflow.runIdentity)}`);
  if (workflow.branchKind) details.push(workflow.branchKind.replace(/_/g, " "));
  if (typeof workflow.branchDepth === "number" && workflow.branchDepth > 0) details.push(`depth ${workflow.branchDepth}`);
  if (workflow.parentRunIdentity) details.push(`parent ${shortIdentifier(workflow.parentRunIdentity)}`);
  if (
    workflow.rootRunIdentity
    && workflow.rootRunIdentity !== workflow.runIdentity
  ) {
    details.push(`root ${shortIdentifier(workflow.rootRunIdentity)}`);
  }
  if (workflow.runFingerprint) details.push(`fingerprint ${shortIdentifier(workflow.runFingerprint)}`);
  if (workflow.resumeCheckpointLabel) details.push(`checkpoint ${workflow.resumeCheckpointLabel}`);
  if (workflow.resumeFromStep) details.push(`resume ${workflow.resumeFromStep}`);
  if (workflow.checkpointContextAvailable === true) details.push("checkpoint state ready");
  if (workflow.checkpointContextAvailable === false && workflow.continuedErrorSteps.length > 0) {
    details.push("checkpoint state missing");
  }
  if (workflow.threadContinueMessage) details.push("thread continue ready");
  if (workflow.approvalRecoveryMessage) details.push("approval recovery ready");
  return details;
}

export function buildWorkflowReplayDraft(workflow: WorkflowRunRecord): string {
  if (workflow.retryFromStepDraft) {
    return workflow.retryFromStepDraft;
  }
  if (workflow.replayDraft) {
    return workflow.replayDraft;
  }
  const inputs = workflow.arguments
    ? Object.entries(workflow.arguments).map(([name, value]) => `${name}=${JSON.stringify(value)}`)
    : [];
  const base = inputs.length
    ? `Run workflow "${workflow.workflowName}" with ${inputs.join(", ")}.`
    : `Run workflow "${workflow.workflowName}".`;
  const warnings: string[] = [];
  if (workflow.executionBoundaries?.length) {
    warnings.push(`Execution boundaries: ${workflow.executionBoundaries.join(", ")}.`);
  }
  if (workflow.riskLevel) {
    warnings.push(`Risk level: ${workflow.riskLevel}.`);
  }
  if (workflow.pendingApprovalCount) {
    warnings.push(`This workflow currently has ${workflow.pendingApprovalCount} pending approval(s).`);
  }
  if (workflow.acceptsSecretRefs) {
    warnings.push("This workflow can cross secret-reference injection boundaries.");
  }
  if (workflow.checkpointContextAvailable === false && workflow.continuedErrorSteps.length > 0) {
    warnings.push("Checkpoint state was not persisted for the failed step, so only a full rerun is available.");
  }
  return [base, ...warnings].join("\n");
}

export function replayBlockCopy(reason: string | null | undefined): string {
  switch (reason) {
    case "pending_approval":
      return "pending approval";
    case "workflow_unavailable":
      return "workflow unavailable";
    case "workflow_disabled":
      return "workflow disabled";
    case "secret_ref_surface":
      return "secret-ref surface";
    case "secret_bearing_boundary":
      return "secret-bearing boundary";
    case "high_risk_requires_manual_reentry":
      return "high-risk replay";
    default:
      return "manual review required";
  }
}
