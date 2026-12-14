import { useCallback, useEffect, useMemo, useRef, useState, type Dispatch, type RefObject, type SetStateAction } from "react";
import { API_URL } from "../config/constants";
import { apiFetch } from "../lib/api";
import type { WorkflowInfo } from "../components/settings/workflowDraft";
import type { WorkflowRunRecord } from "../components/cockpit/inspector";
import {
  buildExtensionManifestEntity,
  buildMcpEntity,
  buildSkillEntity,
  buildWorkflowDefinitionEntity,
  readActionList,
} from "../components/cockpit/cockpitViewShared";
import {
  buildExtensionStudioDraft,
  managedFileName,
  normalizeExtensionLifecycleApprovalDetail,
} from "../components/cockpit/extensionStudioModel";
import type {
  CapabilityAction,
  CapabilityPreflightResponse,
  ExtensionPackageInfo,
  ExtensionPathPreview,
  ExtensionScaffoldResponse,
  ExtensionStudioEntry,
  ExtensionStudioFileInfo,
  McpServerInfo,
  OperatorEntity,
  SkillInfo,
  WorkflowDiagnosticsPayload,
} from "../components/cockpit/cockpitViewTypes";

export interface ExtensionStudioInputs {
  skills: SkillInfo[];
  mcpServers: McpServerInfo[];
  workflows: WorkflowInfo[];
  extensionPackages: ExtensionPackageInfo[];
  refreshCockpit: (isCancelled?: () => boolean) => Promise<void>;
  appendOperatorFeed: (summary: string, status: "info" | "success" | "failed") => void;
  openApprovalsPane: (approvalId?: string) => void;
}

export interface ExtensionStudioState {
  studioOpen: boolean;
  setStudioOpen: Dispatch<SetStateAction<boolean>>;
  studioSelectedId: string | null;
  setStudioSelectedId: Dispatch<SetStateAction<string | null>>;
  studioDraft: string;
  setStudioDraft: Dispatch<SetStateAction<string>>;
  studioStatus: string | null;
  setStudioStatus: Dispatch<SetStateAction<string | null>>;
  studioPackageStatus: string | null;
  setStudioPackageStatus: Dispatch<SetStateAction<string | null>>;
  studioPackagePreview: ExtensionPathPreview | null;
  setStudioPackagePreview: Dispatch<SetStateAction<ExtensionPathPreview | null>>;
  studioBusy: string | null;
  setStudioBusy: Dispatch<SetStateAction<string | null>>;
  studioPreflight: CapabilityPreflightResponse | null;
  setStudioPreflight: Dispatch<SetStateAction<CapabilityPreflightResponse | null>>;
  studioWorkflowDiagnostics: WorkflowDiagnosticsPayload | null;
  setStudioWorkflowDiagnostics: Dispatch<SetStateAction<WorkflowDiagnosticsPayload | null>>;
  studioDraftValidation: Record<string, unknown> | null;
  setStudioDraftValidation: Dispatch<SetStateAction<Record<string, unknown> | null>>;
  studioMcpTestResult: Record<string, unknown> | null;
  setStudioMcpTestResult: Dispatch<SetStateAction<Record<string, unknown> | null>>;
  studioMcpUrl: string;
  setStudioMcpUrl: Dispatch<SetStateAction<string>>;
  studioMcpDescription: string;
  setStudioMcpDescription: Dispatch<SetStateAction<string>>;
  studioExtensionPath: string;
  setStudioExtensionPath: Dispatch<SetStateAction<string>>;
  studioScaffoldName: string;
  setStudioScaffoldName: Dispatch<SetStateAction<string>>;
  studioScaffoldDisplayName: string;
  setStudioScaffoldDisplayName: Dispatch<SetStateAction<string>>;
  studioExtensionConfigDraft: string;
  setStudioExtensionConfigDraft: Dispatch<SetStateAction<string>>;
  studioExtensionConfigDirty: boolean;
  setStudioExtensionConfigDirty: Dispatch<SetStateAction<boolean>>;
  extensionPackagesById: Map<string, ExtensionPackageInfo>;
  studioEntries: ExtensionStudioEntry[];
  selectedStudioEntry: ExtensionStudioEntry | null;
  selectedExtensionPackage: ExtensionPackageInfo | null;
  studioMcpReadOnly: boolean;
  selectedExtensionToggleAction: { nextEnabled: boolean; label: string } | null;
  studioRecommendedActions: CapabilityAction[];
  studioPackageAction: { key: string; label: string; disabled: boolean };
  studioSidebarSections: {
    packages: { extension: ExtensionPackageInfo; entries: ExtensionStudioEntry[] }[];
    standalone: ExtensionStudioEntry[];
  };
  studioWorkflowErrors: WorkflowDiagnosticsPayload["load_errors"];
  studioEntryForWorkflowRun: (workflow: WorkflowRunRecord) => ExtensionStudioEntry | null;
  handleExtensionLifecycleFailure: (
    payload: unknown,
    fallbackMessage: string,
    setStatus: (value: string) => void,
  ) => Promise<boolean>;
  openExtensionStudio: (entry: ExtensionStudioEntry | null) => void;
  openExtensionStudioForEntity: (entity: OperatorEntity | null) => void;
  refreshStudioValidation: () => Promise<void>;
  saveStudioDraft: () => Promise<void>;
  saveStudioMcpConfig: () => Promise<void>;
  validateStudioExtensionPath: () => Promise<void>;
  scaffoldStudioSkillPack: () => Promise<void>;
  installStudioExtensionPath: () => Promise<void>;
  updateStudioExtensionPath: () => Promise<void>;
  setSelectedExtensionEnabled: (enabled: boolean) => Promise<void>;
  saveSelectedExtensionMetadata: () => Promise<void>;
  removeSelectedExtension: () => Promise<void>;
}

/** The studio state plus the refs its effects share (#1529). */
export interface ExtensionStudioHook extends ExtensionStudioState {
  studioSelectionRef: RefObject<string | null>;
  studioExtensionConfigSelectionRef: RefObject<string | null>;
  studioLoadRequestRef: RefObject<number>;
}

export function useExtensionStudio({
  skills,
  mcpServers,
  workflows,
  extensionPackages,
  refreshCockpit,
  appendOperatorFeed,
  openApprovalsPane,
}: ExtensionStudioInputs): ExtensionStudioHook {

  // ---- moved verbatim from CockpitView (state) ----
  const [studioOpen, setStudioOpen] = useState(false);
  const [studioSelectedId, setStudioSelectedId] = useState<string | null>(null);
  const [studioDraft, setStudioDraft] = useState("");
  const [studioStatus, setStudioStatus] = useState<string | null>(null);
  const [studioPackageStatus, setStudioPackageStatus] = useState<string | null>(null);
  const [studioPackagePreview, setStudioPackagePreview] = useState<ExtensionPathPreview | null>(null);
  const [studioBusy, setStudioBusy] = useState<string | null>(null);
  const [studioPreflight, setStudioPreflight] = useState<CapabilityPreflightResponse | null>(null);
  const [studioWorkflowDiagnostics, setStudioWorkflowDiagnostics] = useState<WorkflowDiagnosticsPayload | null>(null);
  const [studioDraftValidation, setStudioDraftValidation] = useState<Record<string, unknown> | null>(null);
  const [studioMcpTestResult, setStudioMcpTestResult] = useState<Record<string, unknown> | null>(null);
  const [studioMcpUrl, setStudioMcpUrl] = useState("");
  const [studioMcpDescription, setStudioMcpDescription] = useState("");
  const [studioExtensionPath, setStudioExtensionPath] = useState("");
  const [studioScaffoldName, setStudioScaffoldName] = useState("");
  const [studioScaffoldDisplayName, setStudioScaffoldDisplayName] = useState("");
  const [studioExtensionConfigDraft, setStudioExtensionConfigDraft] = useState("{}");
  const [studioExtensionConfigDirty, setStudioExtensionConfigDirty] = useState(false);

  // ---- moved verbatim from CockpitView (refs) ----
  const studioExtensionConfigSelectionRef = useRef<string | null>(null);
  const studioSelectionRef = useRef<string | null>(null);
  const studioLoadRequestRef = useRef(0);
  const studioValidationRequestRef = useRef(0);
  const studioSaveRequestRef = useRef(0);

  // ---- moved verbatim from CockpitView (ext-packages-by-id) ----
  const extensionPackagesById = useMemo(
    () => new Map(extensionPackages.map((item) => [item.id, item])),
    [extensionPackages],
  );

  // ---- moved verbatim from CockpitView (match-package-file) ----
  const matchPackageFile = useCallback(
    (
      extensionId: string | null | undefined,
      displayType: "skill" | "workflow" | "mcp_server",
      name: string,
      filePath: string | null | undefined,
    ): ExtensionStudioFileInfo | null => {
      if (!extensionId) return null;
      const extensionPackage = extensionPackagesById.get(extensionId);
      if (!extensionPackage) return null;
      return extensionPackage.studio_files.find((entry) => {
        if (entry.role !== "contribution" || entry.display_type !== displayType) return false;
        if (entry.name === name) return true;
        return typeof entry.resolved_path === "string" && !!filePath && entry.resolved_path === filePath;
      }) ?? null;
    },
    [extensionPackagesById],
  );

  // ---- moved verbatim from CockpitView (studio-entries) ----
  const studioEntries = useMemo<ExtensionStudioEntry[]>(
    () => [
      ...workflows.map((workflow) => ({
        ...(() => {
          const packageFile = matchPackageFile(workflow.extension_id, "workflow", workflow.name, workflow.file_path);
          const extensionPackage = workflow.extension_id ? extensionPackagesById.get(workflow.extension_id) ?? null : null;
          return {
            extensionId: workflow.extension_id ?? null,
            packageReference: packageFile?.reference ?? null,
            packageDisplayName: extensionPackage?.display_name ?? null,
            packageVersion: extensionPackage?.version ?? null,
            packageLocation: extensionPackage?.location ?? null,
            packageTrust: extensionPackage?.trust ?? null,
            studioFormat: packageFile?.format ?? null,
            saveSupported: workflow.extension_id ? (packageFile?.save_supported ?? false) : true,
            validationSupported: workflow.extension_id ? (packageFile?.validation_supported ?? false) : true,
          };
        })(),
        id: `workflow:${workflow.name}`,
        entityType: "workflow_definition" as const,
        name: workflow.name,
        summary: workflow.description,
        availability: workflow.availability ?? (workflow.is_available === false ? "blocked" : "ready"),
        meta: `${workflow.risk_level} risk · ${workflow.step_count} steps`,
        entity: buildWorkflowDefinitionEntity(workflow),
      })),
      ...skills.map((skill) => ({
        id: `skill:${skill.name}`,
        entityType: "skill" as const,
        name: skill.name,
        summary: skill.description ?? "Skill capability",
        availability: skill.availability ?? (skill.enabled ? "ready" : "disabled"),
        meta: skill.user_invocable ? "invocable skill" : "support skill",
        entity: buildSkillEntity(skill),
        ...(() => {
          const packageFile = matchPackageFile(skill.extension_id, "skill", skill.name, skill.file_path ?? null);
          const extensionPackage = skill.extension_id ? extensionPackagesById.get(skill.extension_id) ?? null : null;
          return {
            extensionId: skill.extension_id ?? null,
            packageReference: packageFile?.reference ?? null,
            packageDisplayName: extensionPackage?.display_name ?? null,
            packageVersion: extensionPackage?.version ?? null,
            packageLocation: extensionPackage?.location ?? null,
            packageTrust: extensionPackage?.trust ?? null,
            studioFormat: packageFile?.format ?? null,
            saveSupported: skill.extension_id ? (packageFile?.save_supported ?? false) : true,
            validationSupported: skill.extension_id ? (packageFile?.validation_supported ?? false) : true,
          };
        })(),
      })),
      ...mcpServers.map((server) => ({
        ...(() => {
          const extensionPackage = server.extension_id ? extensionPackagesById.get(server.extension_id) ?? null : null;
          const packagedServer = server.source === "extension" && !!server.extension_id;
          return {
            extensionId: server.extension_id ?? null,
            packageReference: server.extension_reference ?? null,
            packageDisplayName: extensionPackage?.display_name ?? server.extension_display_name ?? null,
            packageVersion: extensionPackage?.version ?? null,
            packageLocation: extensionPackage?.location ?? null,
            packageTrust: extensionPackage?.trust ?? null,
            studioFormat: null,
            saveSupported: packagedServer ? false : true,
            validationSupported: packagedServer ? false : true,
          };
        })(),
        id: `mcp:${server.name}`,
        entityType: "mcp" as const,
        name: server.name,
        summary: server.description || server.url || "MCP server",
        availability: server.availability ?? server.status ?? "unknown",
        meta: `${server.status ?? "unknown"} · ${server.tool_count ?? 0} tools`,
        entity: buildMcpEntity(server),
      })),
      ...extensionPackages.map((extensionPackage) => {
        const manifestFile = extensionPackage.studio_files.find((entry) => entry.role === "manifest") ?? null;
        return {
          id: `extension:${extensionPackage.id}`,
          entityType: "extension_manifest" as const,
          name: extensionPackage.display_name,
          summary: extensionPackage.summary || extensionPackage.description || "Extension package manifest",
          availability: extensionPackage.status,
          meta: `${extensionPackage.location} · ${extensionPackage.trust} · ${extensionPackage.version ?? "unknown version"}`,
          entity: buildExtensionManifestEntity(extensionPackage),
          extensionId: extensionPackage.id,
          packageReference: manifestFile?.reference ?? null,
          packageDisplayName: extensionPackage.display_name,
          packageVersion: extensionPackage.version ?? null,
          packageLocation: extensionPackage.location,
          packageTrust: extensionPackage.trust,
          studioFormat: manifestFile?.format ?? "yaml",
          saveSupported: manifestFile?.save_supported ?? false,
          validationSupported: manifestFile?.validation_supported ?? false,
        };
      }),
    ],
    [extensionPackages, extensionPackagesById, matchPackageFile, mcpServers, skills, workflows],
  );

  // ---- moved verbatim from CockpitView (memos-and-effects) ----
  const selectedStudioEntry = useMemo(
    () => studioEntries.find((entry) => entry.id === studioSelectedId) ?? studioEntries[0] ?? null,
    [studioEntries, studioSelectedId],
  );
  const selectedExtensionPackage = useMemo(
    () => (
      selectedStudioEntry?.extensionId
        ? extensionPackagesById.get(selectedStudioEntry.extensionId) ?? null
        : null
    ),
    [extensionPackagesById, selectedStudioEntry?.extensionId],
  );
  const studioMcpReadOnly = selectedStudioEntry?.entityType === "mcp" && !!selectedStudioEntry.extensionId;
  const selectedExtensionToggleAction = useMemo(() => {
    if (!selectedExtensionPackage) return null;
    const currentlyEnabled = selectedExtensionPackage.enabled !== false;
    const toggleSupported = currentlyEnabled
      ? selectedExtensionPackage.disable_supported
      : selectedExtensionPackage.enable_supported;
    if (!toggleSupported) return null;
    const scopeLabel =
      selectedExtensionPackage.enabled_scope === "toggleable_contributions"
        ? "contributions"
        : "extension";
    return {
      nextEnabled: !currentlyEnabled,
      label: `${currentlyEnabled ? "Disable" : "Enable"} ${scopeLabel}`,
    };
  }, [selectedExtensionPackage]);
  const studioRecommendedActions = useMemo(
    () => readActionList(selectedStudioEntry?.entity.details.recommended_actions),
    [selectedStudioEntry],
  );
  const studioPackagePreviewIssueCount = useMemo(() => {
    if (!studioPackagePreview || !Array.isArray(studioPackagePreview.results)) return 0;
    return studioPackagePreview.results.reduce((count, result) => {
      const issues = Array.isArray(result?.issues) ? result.issues.length : 0;
      return count + issues;
    }, 0);
  }, [studioPackagePreview]);
  const studioPackagePreviewHasLoadErrors = useMemo(
    () => Array.isArray(studioPackagePreview?.load_errors) && studioPackagePreview.load_errors.length > 0,
    [studioPackagePreview],
  );
  const studioPackagePreviewActionable = useMemo(
    () => Boolean(studioPackagePreview?.ok)
      && !studioPackagePreviewHasLoadErrors
      && studioPackagePreviewIssueCount === 0,
    [studioPackagePreview, studioPackagePreviewHasLoadErrors, studioPackagePreviewIssueCount],
  );
  const studioPackageAction = useMemo(() => {
    const lifecyclePlan = studioPackagePreview?.lifecycle_plan;
    const recommendedAction = lifecyclePlan?.recommended_action ?? "install";
    if (recommendedAction === "update") {
      return {
        key: "update",
        label: "Update package",
        disabled: !studioPackagePreviewActionable,
      };
    }
    if (recommendedAction === "none") {
      return {
        key: "none",
        label: "Up to date",
        disabled: true,
      };
    }
    return {
      key: "install",
      label: "Install package",
      disabled: !studioPackagePreviewActionable,
    };
  }, [studioPackagePreview, studioPackagePreviewActionable]);
  const studioSidebarSections = useMemo(() => {
    const grouped = new Map<string, ExtensionStudioEntry[]>();
    extensionPackages.forEach((extensionPackage) => {
      grouped.set(extensionPackage.id, []);
    });
    const standalone: ExtensionStudioEntry[] = [];
    studioEntries.forEach((entry) => {
      if (entry.extensionId && grouped.has(entry.extensionId)) {
        grouped.get(entry.extensionId)?.push(entry);
      } else {
        standalone.push(entry);
      }
    });
    const sortEntries = (entries: ExtensionStudioEntry[]) => entries.slice().sort((left, right) => {
      if (left.entityType === "extension_manifest" && right.entityType !== "extension_manifest") return -1;
      if (right.entityType === "extension_manifest" && left.entityType !== "extension_manifest") return 1;
      return left.name.localeCompare(right.name);
    });
    return {
      packages: extensionPackages
        .map((extensionPackage) => ({
          extension: extensionPackage,
          entries: sortEntries(grouped.get(extensionPackage.id) ?? []),
        }))
        .filter((group) => group.entries.length > 0),
      standalone: sortEntries(standalone),
    };
  }, [extensionPackages, studioEntries]);

  // ---- moved verbatim from CockpitView (memo-workflow-errors) ----
  const studioWorkflowErrors = useMemo(() => {
    if (!studioWorkflowDiagnostics || !selectedStudioEntry) return [];
    const filePath = typeof selectedStudioEntry.entity.details.file_path === "string"
      ? selectedStudioEntry.entity.details.file_path
      : null;
    const errors = Array.isArray(studioWorkflowDiagnostics.load_errors)
      ? studioWorkflowDiagnostics.load_errors
      : [];
    if (!filePath) return errors;
    return errors.filter((entry) => entry.file_path === filePath || entry.message.includes(selectedStudioEntry.name));
  }, [selectedStudioEntry, studioWorkflowDiagnostics]);


  // ---- moved verbatim from CockpitView (fn-studio-entry-for-run) ----
  function studioEntryForWorkflowRun(workflow: WorkflowRunRecord): ExtensionStudioEntry | null {
    return studioEntries.find(
      (entry) => entry.entityType === "workflow_definition" && entry.name === workflow.workflowName,
    ) ?? null;
  }

  // ---- moved verbatim from CockpitView (fn-lifecycle-failure) ----
  async function handleExtensionLifecycleFailure(
    payload: unknown,
    fallbackMessage: string,
    setStatus: (value: string) => void,
  ): Promise<boolean> {
    const approvalDetail = normalizeExtensionLifecycleApprovalDetail(payload);
    if (approvalDetail) {
      setStatus(`${approvalDetail.message} Review Pending approvals, then retry.`);
      openApprovalsPane(approvalDetail.approval_id || undefined);
      appendOperatorFeed(
        `${approvalDetail.tool_name} requires ${approvalDetail.risk_level} approval`,
        "info",
      );
      return true;
    }

    const detail = payload && typeof payload === "object" && !Array.isArray(payload)
      ? (payload as { detail?: unknown }).detail
      : null;
    setStatus(typeof detail === "string" ? detail : fallbackMessage);
    return false;
  }

  // ---- moved verbatim from CockpitView (fn-open-studio) ----
  function openExtensionStudio(entry: ExtensionStudioEntry | null) {
    if (!entry) return;
    setStudioSelectedId(entry.id);
    setStudioOpen(true);
  }

  function openExtensionStudioForEntity(entity: OperatorEntity | null) {
    if (!entity) return;
    const match = studioEntries.find(
      (entry) => entry.entityType === entity.entityType && entry.name === entity.name,
    );
    if (match) {
      openExtensionStudio(match);
      return;
    }
    if (entity.entityType === "workflow_definition" || entity.entityType === "skill" || entity.entityType === "mcp") {
      setStudioSelectedId(`${entity.entityType === "workflow_definition" ? "workflow" : entity.entityType}:${entity.name}`);
      setStudioOpen(true);
    }
  }

  // ---- moved verbatim from CockpitView (fn-studio-callbacks) ----
  async function refreshStudioValidation() {
    if (!selectedStudioEntry) return;
    const entry = selectedStudioEntry;
    const entryId = entry.id;
    const fileName = managedFileName(entry.entity.details.file_path);
    const requestId = ++studioValidationRequestRef.current;
    setStudioBusy("validation");
    setStudioStatus(`Validating ${entry.name}...`);
    try {
      if (entry.entityType === "extension_manifest" && entry.extensionId && entry.packageReference) {
        const response = await apiFetch(
          `${API_URL}/api/extensions/${encodeURIComponent(entry.extensionId)}/source?reference=${encodeURIComponent(entry.packageReference)}`,
        );
        const payload = await response.json().catch(() => null);
        if (requestId !== studioValidationRequestRef.current || studioSelectionRef.current !== entryId) return;
        setStudioDraftValidation(
          payload?.validation && typeof payload.validation === "object"
            ? payload.validation as Record<string, unknown>
            : null,
        );
        if (!response.ok) {
          setStudioStatus(typeof payload?.detail === "string" ? payload.detail : `Failed to validate ${entry.name}`);
        } else {
          setStudioStatus(`${entry.packageDisplayName ?? entry.name} manifest is valid`);
        }
        return;
      }

      if (entry.entityType === "workflow_definition") {
        const [validationResponse, preflightResponse, diagnosticsResponse] = await Promise.all([
          apiFetch(`${API_URL}/api/workflows/validate`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ content: studioDraft, file_name: fileName }),
          }),
          apiFetch(
            `${API_URL}/api/capabilities/preflight?target_type=workflow&name=${encodeURIComponent(entry.name)}`,
          ),
          apiFetch(`${API_URL}/api/workflows/diagnostics`),
        ]);

        const validationPayload = await validationResponse.json().catch(() => null);
        const preflightPayload = preflightResponse.ok
          ? await preflightResponse.json() as CapabilityPreflightResponse
          : null;
        const diagnosticsPayload = diagnosticsResponse.ok
          ? await diagnosticsResponse.json() as WorkflowDiagnosticsPayload
          : null;
        if (requestId !== studioValidationRequestRef.current || studioSelectionRef.current !== entryId) return;
        setStudioDraftValidation(validationPayload && typeof validationPayload === "object" ? validationPayload : null);
        setStudioPreflight(preflightPayload);
        setStudioWorkflowDiagnostics(diagnosticsPayload);
        setStudioStatus(
          validationPayload?.valid === false
            ? `${entry.name} has draft validation errors`
            : preflightPayload?.ready
            ? `${entry.name} is runtime-ready`
            : `${entry.name} still has runtime blockers`,
        );
        return;
      }

      if (entry.entityType === "skill") {
        const response = await apiFetch(`${API_URL}/api/skills/validate`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ content: studioDraft, file_name: fileName }),
        });
        const payload = await response.json().catch(() => null);
        if (requestId !== studioValidationRequestRef.current || studioSelectionRef.current !== entryId) return;
        setStudioDraftValidation(payload && typeof payload === "object" ? payload : null);
        if (!response.ok) {
          setStudioStatus(typeof payload?.detail === "string" ? payload.detail : `Failed to validate ${entry.name}`);
        } else if (payload?.valid === false) {
          setStudioStatus(`${entry.name} has draft validation errors`);
        } else if (Array.isArray(payload?.missing_tools) && payload.missing_tools.length > 0) {
          setStudioStatus(`${entry.name} saves cleanly but still needs runtime tools`);
        } else {
          setStudioStatus(`${entry.name} is valid and runtime-ready`);
        }
        return;
      }

      if (entry.entityType === "mcp") {
        const response = await apiFetch(`${API_URL}/api/mcp/servers/validate`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            name: entry.name,
            url: studioMcpUrl.trim(),
            description: studioMcpDescription.trim(),
            enabled: Boolean(entry.entity.details.enabled ?? true),
            headers:
              entry.entity.details.headers && typeof entry.entity.details.headers === "object"
                ? entry.entity.details.headers
                : null,
            auth_hint:
              typeof entry.entity.details.auth_hint === "string"
                ? entry.entity.details.auth_hint
                : "",
          }),
        });
        const payload = await response.json().catch(() => null);
        if (requestId !== studioValidationRequestRef.current || studioSelectionRef.current !== entryId) return;
        setStudioMcpTestResult(payload && typeof payload === "object" ? payload : null);
        if (!response.ok) {
          setStudioStatus(
            typeof payload?.detail === "string" ? payload.detail : `${entry.name} test failed`,
          );
        } else if (payload?.valid === false) {
          const issues = Array.isArray(payload?.issues)
            ? payload.issues.filter((item: unknown): item is string => typeof item === "string")
            : [];
          setStudioStatus(
            issues.length > 0
              ? issues[0]
              : `${entry.name} config has validation issues`,
          );
        } else {
          const warnings = Array.isArray(payload?.warnings)
            ? payload.warnings.filter((item: unknown): item is string => typeof item === "string")
            : [];
          setStudioStatus(
            payload?.status === "auth_required"
              ? `${entry.name} config is valid but still needs auth`
              : warnings.length > 0
                ? warnings[0]
                : `${entry.name} config is ready to test`,
          );
        }
        return;
      }
    } catch {
      if (requestId === studioValidationRequestRef.current && studioSelectionRef.current === entryId) {
        setStudioStatus(`Failed to validate ${entry.name}`);
      }
    } finally {
      if (requestId === studioValidationRequestRef.current && studioSelectionRef.current === entryId) {
        setStudioBusy(null);
      }
    }
  }

  async function saveStudioDraft() {
    if (!selectedStudioEntry || selectedStudioEntry.entityType === "mcp") {
      await saveStudioMcpConfig();
      return;
    }
    const entry = selectedStudioEntry;
    if (entry.extensionId && !entry.packageReference) {
      setStudioStatus(`Reload extension packages before saving ${entry.name}`);
      return;
    }
    const entryId = entry.id;
    const fileName = managedFileName(entry.entity.details.file_path);
    const requestId = ++studioSaveRequestRef.current;
    setStudioBusy("save");
    setStudioStatus(`Saving ${entry.name}...`);
    try {
      if (entry.extensionId && entry.packageReference) {
        const response = await apiFetch(`${API_URL}/api/extensions/${encodeURIComponent(entry.extensionId)}/source`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            reference: entry.packageReference,
            content: studioDraft,
          }),
        });
        const payload = await response.json().catch(() => null);
        if (!response.ok) {
          if (requestId === studioSaveRequestRef.current && studioSelectionRef.current === entryId) {
            setStudioStatus(
              typeof payload?.detail === "string"
                ? payload.detail
                : `Failed to save ${entry.name}`,
            );
          }
          return;
        }
        await refreshCockpit();
        if (requestId !== studioSaveRequestRef.current || studioSelectionRef.current !== entryId) return;
        setStudioDraftValidation(
          payload?.validation && typeof payload.validation === "object"
            ? payload.validation as Record<string, unknown>
            : null,
        );
        setStudioStatus(
          entry.entityType === "extension_manifest"
            ? `${entry.packageDisplayName ?? entry.name} manifest saved`
            : `${entry.name} saved`,
        );
        appendOperatorFeed(
          entry.entityType === "extension_manifest"
            ? `${entry.packageDisplayName ?? entry.name} manifest saved`
            : `${entry.name} saved`,
          "success",
        );
        return;
      }

      const endpoint = entry.entityType === "workflow_definition"
        ? `${API_URL}/api/workflows/save`
        : `${API_URL}/api/skills/save`;
      const response = await apiFetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          content: studioDraft,
          file_name: fileName,
        }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        const detail = payload?.detail;
        if (requestId === studioSaveRequestRef.current && studioSelectionRef.current === entryId) {
          setStudioStatus(
            typeof detail === "string"
              ? detail
              : `Failed to save ${entry.name}`,
          );
          if (detail && typeof detail === "object") {
            setStudioDraftValidation(detail as Record<string, unknown>);
          }
        }
        return;
      }
      await refreshCockpit();
      if (requestId !== studioSaveRequestRef.current || studioSelectionRef.current !== entryId) return;
      await refreshStudioValidation();
      if (requestId !== studioSaveRequestRef.current || studioSelectionRef.current !== entryId) return;
      setStudioStatus(`${entry.name} saved`);
      appendOperatorFeed(`${entry.name} saved`, "success");
    } catch {
      if (requestId === studioSaveRequestRef.current && studioSelectionRef.current === entryId) {
        setStudioStatus(`Failed to save ${entry.name}`);
      }
    } finally {
      if (requestId === studioSaveRequestRef.current && studioSelectionRef.current === entryId) {
        setStudioBusy(null);
      }
    }
  }

  async function saveStudioMcpConfig() {
    if (!selectedStudioEntry || selectedStudioEntry.entityType !== "mcp") return;
    const entry = selectedStudioEntry;
    const entryId = entry.id;
    const requestId = ++studioSaveRequestRef.current;
    setStudioBusy("save");
    setStudioStatus(`Saving ${entry.name}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/mcp/servers/${entry.name}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url: studioMcpUrl.trim(),
          description: studioMcpDescription.trim(),
        }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        if (requestId === studioSaveRequestRef.current && studioSelectionRef.current === entryId) {
          setStudioStatus(
            typeof payload?.detail === "string" ? payload.detail : `Failed to save ${entry.name}`,
          );
        }
        return;
      }
      await refreshCockpit();
      if (requestId !== studioSaveRequestRef.current || studioSelectionRef.current !== entryId) return;
      setStudioStatus(`${entry.name} config saved`);
      appendOperatorFeed(`${entry.name} config saved`, "success");
    } catch {
      if (requestId === studioSaveRequestRef.current && studioSelectionRef.current === entryId) {
        setStudioStatus(`Failed to save ${entry.name}`);
      }
    } finally {
      if (requestId === studioSaveRequestRef.current && studioSelectionRef.current === entryId) {
        setStudioBusy(null);
      }
    }
  }

  async function validateStudioExtensionPath() {
    const path = studioExtensionPath.trim();
    if (!path) {
      setStudioPackageStatus("Enter a local extension package path first");
      return;
    }
    setStudioBusy("extension-validate");
    setStudioPackagePreview(null);
    setStudioPackageStatus(`Validating ${path}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/extensions/validate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        setStudioPackageStatus(
          typeof payload?.detail === "string"
            ? payload.detail
            : `Failed to validate ${path}`,
        );
        return;
      }
      const preview = payload as ExtensionPathPreview;
      setStudioPackagePreview(preview);
      const issueCount = Array.isArray(payload?.results)
        ? payload.results.reduce((count: number, result: unknown) => {
          if (!result || typeof result !== "object" || Array.isArray(result)) return count;
          const issues = Array.isArray((result as { issues?: unknown }).issues)
            ? ((result as { issues?: unknown }).issues as unknown[]).length
            : 0;
          return count + issues;
        }, 0)
        : 0;
      const loadErrorCount = Array.isArray(payload?.load_errors) ? payload.load_errors.length : 0;
      const lifecyclePlan = preview.lifecycle_plan;
      const packageLabel = payload?.display_name ?? payload?.extension_id ?? path;
      const currentVersion = lifecyclePlan?.current_version;
      const candidateVersion = lifecyclePlan?.candidate_version ?? payload?.version;
      const location = lifecyclePlan?.current_location;
      const validationFailureSummary = [
        issueCount > 0 ? `${issueCount} doctor issue${issueCount === 1 ? "" : "s"}` : null,
        loadErrorCount > 0 ? `${loadErrorCount} load error${loadErrorCount === 1 ? "" : "s"}` : null,
      ].filter(Boolean).join(" and ");
      setStudioPackageStatus(
        issueCount > 0 || loadErrorCount > 0 || payload?.ok === false
          ? `${packageLabel} failed validation${validationFailureSummary ? ` with ${validationFailureSummary}` : ""}`
          : lifecyclePlan?.recommended_action === "update"
            ? `${packageLabel} can update ${currentVersion ?? "installed package"} -> ${candidateVersion ?? "candidate"}`
            : lifecyclePlan?.mode === "workspace_override"
              ? `${packageLabel} will install as a workspace override for the ${location ?? "bundled"} package`
              : lifecyclePlan?.recommended_action === "none"
                ? `${packageLabel} is already up to date`
                : `${packageLabel} is valid and installable`,
      );
    } catch {
      setStudioPackagePreview(null);
      setStudioPackageStatus(`Failed to validate ${path}`);
    } finally {
      setStudioBusy(null);
    }
  }

  async function scaffoldStudioSkillPack() {
    const packageName = studioScaffoldName.trim();
    const displayName = studioScaffoldDisplayName.trim() || packageName;
    if (!packageName) {
      setStudioPackageStatus("Enter a package slug before scaffolding");
      return;
    }
    setStudioBusy("extension-scaffold");
    setStudioPackagePreview(null);
    setStudioPackageStatus(`Scaffolding ${displayName}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/extensions/scaffold`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          package_name: packageName,
          display_name: displayName,
          kind: "capability-pack",
          contributions: ["skills"],
        }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        setStudioPackageStatus(
          typeof payload?.detail === "string"
            ? payload.detail
            : `Failed to scaffold ${displayName}`,
        );
        return;
      }
      const scaffold = payload as ExtensionScaffoldResponse;
      setStudioExtensionPath(scaffold.path);
      setStudioPackagePreview(scaffold.preview);
      const scaffoldLabel = scaffold.preview.display_name ?? displayName;
      const invalidScaffold = scaffold.status !== "scaffolded" || scaffold.preview.ok === false;
      if (invalidScaffold) {
        const issueCount = Array.isArray(scaffold.preview.results)
          ? scaffold.preview.results.reduce((count, result) => count + (Array.isArray(result.issues) ? result.issues.length : 0), 0)
          : 0;
        setStudioPackageStatus(
          `${scaffoldLabel} scaffolded but needs fixes${issueCount > 0 ? ` (${issueCount} issue${issueCount === 1 ? "" : "s"})` : ""}`,
        );
        appendOperatorFeed(
          `Scaffolded extension package needs fixes: ${scaffoldLabel}`,
          "info",
        );
        return;
      }
      setStudioPackageStatus(
        `${scaffoldLabel} scaffolded with ${scaffold.created_files.length} file${scaffold.created_files.length === 1 ? "" : "s"}`,
      );
      appendOperatorFeed(`Scaffolded extension package: ${scaffoldLabel}`, "success");
    } catch {
      setStudioPackageStatus(`Failed to scaffold ${displayName}`);
    } finally {
      setStudioBusy(null);
    }
  }

  async function installStudioExtensionPath() {
    const path = studioExtensionPath.trim();
    if (!path) {
      setStudioPackageStatus("Enter a local extension package path first");
      return;
    }
    setStudioBusy("extension-install");
    setStudioPackageStatus(`Installing ${path}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/extensions/install`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        await handleExtensionLifecycleFailure(payload, `Failed to install ${path}`, setStudioPackageStatus);
        return;
      }
      await refreshCockpit();
      setStudioPackagePreview(null);
      const extensionId = typeof payload?.extension?.id === "string" ? payload.extension.id : null;
      if (extensionId) {
        setStudioSelectedId(`extension:${extensionId}`);
      }
      setStudioPackageStatus(
        `${payload?.extension?.display_name ?? extensionId ?? path} installed`,
      );
      appendOperatorFeed(
        `Installed extension package: ${payload?.extension?.display_name ?? extensionId ?? path}`,
        "success",
      );
    } catch {
      setStudioPackageStatus(`Failed to install ${path}`);
    } finally {
      setStudioBusy(null);
    }
  }

  async function updateStudioExtensionPath() {
    const path = studioExtensionPath.trim();
    if (!path) {
      setStudioPackageStatus("Enter a local extension package path first");
      return;
    }
    setStudioBusy("extension-update");
    setStudioPackageStatus(`Updating ${path}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/extensions/update`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        await handleExtensionLifecycleFailure(payload, `Failed to update ${path}`, setStudioPackageStatus);
        return;
      }
      await refreshCockpit();
      setStudioPackagePreview(null);
      const extensionId = typeof payload?.extension?.id === "string" ? payload.extension.id : null;
      if (extensionId) {
        setStudioSelectedId(`extension:${extensionId}`);
      }
      setStudioPackageStatus(
        `${payload?.extension?.display_name ?? extensionId ?? path} updated`,
      );
      appendOperatorFeed(
        `Updated extension package: ${payload?.extension?.display_name ?? extensionId ?? path}`,
        "success",
      );
    } catch {
      setStudioPackageStatus(`Failed to update ${path}`);
    } finally {
      setStudioBusy(null);
    }
  }

  async function setSelectedExtensionEnabled(enabled: boolean) {
    const extensionId = selectedExtensionPackage?.id;
    if (!extensionId) return;
    setStudioBusy(enabled ? "extension-enable" : "extension-disable");
    setStudioStatus(`${enabled ? "Enabling" : "Disabling"} ${selectedExtensionPackage.display_name}...`);
    try {
      const response = await apiFetch(
        `${API_URL}/api/extensions/${encodeURIComponent(extensionId)}/${enabled ? "enable" : "disable"}`,
        { method: "POST" },
      );
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        await handleExtensionLifecycleFailure(
          payload,
          `Failed to ${enabled ? "enable" : "disable"} ${selectedExtensionPackage.display_name}`,
          setStudioStatus,
        );
        return;
      }
      await refreshCockpit();
      setStudioStatus(
        `${selectedExtensionPackage.display_name} ${enabled ? "enabled" : "disabled"}`,
      );
      appendOperatorFeed(
        `${selectedExtensionPackage.display_name} ${enabled ? "enabled" : "disabled"}`,
        "success",
      );
    } catch {
      setStudioStatus(`Failed to ${enabled ? "enable" : "disable"} ${selectedExtensionPackage.display_name}`);
    } finally {
      setStudioBusy(null);
    }
  }

  async function saveSelectedExtensionMetadata() {
    const extensionId = selectedExtensionPackage?.id;
    if (!extensionId) return;
    let configPayload: Record<string, unknown>;
    try {
      const parsed = JSON.parse(studioExtensionConfigDraft);
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        setStudioStatus("Extension metadata must be a JSON object");
        return;
      }
      configPayload = parsed as Record<string, unknown>;
    } catch {
      setStudioStatus("Extension metadata must be valid JSON");
      return;
    }
    setStudioBusy("extension-configure");
    setStudioStatus(`Saving metadata for ${selectedExtensionPackage.display_name}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/extensions/${encodeURIComponent(extensionId)}/configure`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ config: configPayload }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        await handleExtensionLifecycleFailure(
          payload,
          `Failed to save metadata for ${selectedExtensionPackage.display_name}`,
          setStudioStatus,
        );
        return;
      }
      setStudioExtensionConfigDirty(false);
      await refreshCockpit();
      setStudioStatus(`${selectedExtensionPackage.display_name} metadata saved`);
      appendOperatorFeed(`${selectedExtensionPackage.display_name} metadata saved`, "success");
    } catch {
      setStudioStatus(`Failed to save metadata for ${selectedExtensionPackage.display_name}`);
    } finally {
      setStudioBusy(null);
    }
  }

  async function removeSelectedExtension() {
    const extensionId = selectedExtensionPackage?.id;
    if (!extensionId) return;
    setStudioBusy("extension-remove");
    setStudioStatus(`Removing ${selectedExtensionPackage.display_name}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/extensions/${encodeURIComponent(extensionId)}`, {
        method: "DELETE",
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        await handleExtensionLifecycleFailure(
          payload,
          `Failed to remove ${selectedExtensionPackage.display_name}`,
          setStudioStatus,
        );
        return;
      }
      await refreshCockpit();
      setStudioSelectedId(null);
      setStudioStatus(`${selectedExtensionPackage.display_name} removed`);
      appendOperatorFeed(`${selectedExtensionPackage.display_name} removed`, "success");
    } catch {
      setStudioStatus(`Failed to remove ${selectedExtensionPackage.display_name}`);
    } finally {
      setStudioBusy(null);
    }
  }

  return {
    studioSelectionRef,
    studioExtensionConfigSelectionRef,
    studioLoadRequestRef,
    studioOpen,
    setStudioOpen,
    studioSelectedId,
    setStudioSelectedId,
    studioDraft,
    setStudioDraft,
    studioStatus,
    setStudioStatus,
    studioPackageStatus,
    setStudioPackageStatus,
    studioPackagePreview,
    setStudioPackagePreview,
    studioBusy,
    setStudioBusy,
    studioPreflight,
    setStudioPreflight,
    studioWorkflowDiagnostics,
    setStudioWorkflowDiagnostics,
    studioDraftValidation,
    setStudioDraftValidation,
    studioMcpTestResult,
    setStudioMcpTestResult,
    studioMcpUrl,
    setStudioMcpUrl,
    studioMcpDescription,
    setStudioMcpDescription,
    studioExtensionPath,
    setStudioExtensionPath,
    studioScaffoldName,
    setStudioScaffoldName,
    studioScaffoldDisplayName,
    setStudioScaffoldDisplayName,
    studioExtensionConfigDraft,
    setStudioExtensionConfigDraft,
    studioExtensionConfigDirty,
    setStudioExtensionConfigDirty,
    extensionPackagesById,
    studioEntries,
    selectedStudioEntry,
    selectedExtensionPackage,
    studioMcpReadOnly,
    selectedExtensionToggleAction,
    studioRecommendedActions,
    studioPackageAction,
    studioSidebarSections,
    studioWorkflowErrors,
    studioEntryForWorkflowRun,
    handleExtensionLifecycleFailure,
    openExtensionStudio,
    openExtensionStudioForEntity,
    refreshStudioValidation,
    saveStudioDraft,
    saveStudioMcpConfig,
    validateStudioExtensionPath,
    scaffoldStudioSkillPack,
    installStudioExtensionPath,
    updateStudioExtensionPath,
    setSelectedExtensionEnabled,
    saveSelectedExtensionMetadata,
    removeSelectedExtension,
  };
}

/**
 * The studio's open-refresh effect. CockpitView calls it where the effect ran before the studio
 * moved into this hook, so the cockpit's effects keep their original order (#1529).
 */
export function useExtensionStudioOpenRefresh(
  studio: ExtensionStudioState,
  refreshCockpit: (isCancelled?: () => boolean) => Promise<void>,
) {
  const { studioOpen } = studio;
  // ---- moved verbatim from CockpitView (effect-open-refresh) ----
  useEffect(() => {
    if (!studioOpen) return;
    let cancelled = false;
    void refreshCockpit(() => cancelled);
    return () => {
      cancelled = true;
    };
  }, [refreshCockpit, studioOpen]);
}

/**
 * The studio's selection, config-draft, selection-normalize and source-load effects, called by
 * CockpitView where they ran before the move, after the operator shortcut effect (#1529).
 */
export function useExtensionStudioSelectionEffects(studio: ExtensionStudioHook) {
  const {
    studioSelectionRef, studioExtensionConfigSelectionRef, studioLoadRequestRef, selectedStudioEntry,
    selectedExtensionPackage, studioExtensionConfigDirty, setStudioExtensionConfigDraft, setStudioExtensionConfigDirty,
    studioOpen, studioSelectedId, studioEntries, setStudioSelectedId, setStudioDraft, setStudioStatus,
    setStudioPreflight, setStudioWorkflowDiagnostics, setStudioDraftValidation, setStudioMcpTestResult,
    setStudioMcpUrl, setStudioMcpDescription,
  } = studio;
  useEffect(() => {
    studioSelectionRef.current = selectedStudioEntry?.id ?? null;
  }, [selectedStudioEntry?.id]);
  useEffect(() => {
    if (selectedStudioEntry?.entityType === "extension_manifest") {
      const nextSelection = selectedExtensionPackage?.id ?? null;
      const nextConfig =
        selectedExtensionPackage?.config && Object.keys(selectedExtensionPackage.config).length > 0
          ? selectedExtensionPackage.config
          : {};
      const nextDraft = JSON.stringify(nextConfig, null, 2);
      const selectionChanged = studioExtensionConfigSelectionRef.current !== nextSelection;
      studioExtensionConfigSelectionRef.current = nextSelection;
      if (selectionChanged || !studioExtensionConfigDirty) {
        setStudioExtensionConfigDraft(nextDraft);
        setStudioExtensionConfigDirty(false);
      }
      return;
    }
    studioExtensionConfigSelectionRef.current = null;
    setStudioExtensionConfigDirty(false);
    setStudioExtensionConfigDraft("{}");
  }, [selectedExtensionPackage?.config, selectedExtensionPackage?.id, selectedStudioEntry?.entityType, studioExtensionConfigDirty]);

  // ---- moved verbatim from CockpitView (effect-selection-normalize) ----
  useEffect(() => {
    if (!studioOpen) return;
    if (!studioSelectedId && studioEntries[0]) {
      setStudioSelectedId(studioEntries[0].id);
      return;
    }
    if (studioSelectedId && !studioEntries.some((entry) => entry.id === studioSelectedId)) {
      setStudioSelectedId(studioEntries[0]?.id ?? null);
    }
  }, [studioEntries, studioOpen, studioSelectedId]);

  // ---- moved verbatim from CockpitView (effect-load-source) ----
  useEffect(() => {
    if (!studioOpen || !selectedStudioEntry) return;
    const entryId = selectedStudioEntry.id;
    const requestId = ++studioLoadRequestRef.current;
    let cancelled = false;
    const fallbackDraft = buildExtensionStudioDraft(selectedStudioEntry.entity);
    setStudioDraft(fallbackDraft);
    setStudioStatus(null);
    setStudioPreflight(null);
    setStudioWorkflowDiagnostics(null);
    setStudioDraftValidation(null);
    setStudioMcpTestResult(null);
    setStudioMcpUrl(typeof selectedStudioEntry.entity.details.url === "string" ? selectedStudioEntry.entity.details.url : "");
    setStudioMcpDescription(
      typeof selectedStudioEntry.entity.details.description === "string"
        ? selectedStudioEntry.entity.details.description
        : "",
    );
    if (selectedStudioEntry.entityType === "mcp" && selectedStudioEntry.extensionId) {
      setStudioStatus("Packaged MCP definitions are read-only here; use connector test/toggle controls or update the package itself.");
    }
    const loadStudioSource = async () => {
      try {
        if (selectedStudioEntry.extensionId && selectedStudioEntry.packageReference && selectedStudioEntry.entityType !== "mcp") {
          const response = await apiFetch(
            `${API_URL}/api/extensions/${encodeURIComponent(selectedStudioEntry.extensionId)}/source?reference=${encodeURIComponent(selectedStudioEntry.packageReference)}`,
          );
          const payload = await response.json().catch(() => null);
          if (
            !cancelled
            && requestId === studioLoadRequestRef.current
            && studioSelectionRef.current === entryId
            && response.ok
            && typeof payload?.content === "string"
          ) {
            setStudioDraft(payload.content);
            setStudioDraftValidation(
              payload.validation && typeof payload.validation === "object"
                ? payload.validation as Record<string, unknown>
                : null,
            );
            if (selectedStudioEntry.entityType === "extension_manifest") {
              setStudioStatus(`${selectedStudioEntry.packageDisplayName ?? selectedStudioEntry.name} manifest loaded`);
            }
          }
          return;
        }
        if (selectedStudioEntry.extensionId && selectedStudioEntry.entityType !== "mcp") {
          if (!cancelled && requestId === studioLoadRequestRef.current && studioSelectionRef.current === entryId) {
            setStudioDraftValidation(null);
            setStudioStatus(`Reload extension package metadata before editing ${selectedStudioEntry.name}`);
          }
          return;
        }
        if (selectedStudioEntry.entityType === "workflow_definition") {
          const response = await apiFetch(`${API_URL}/api/workflows/${encodeURIComponent(selectedStudioEntry.name)}/source`);
          const payload = await response.json().catch(() => null);
          if (
            !cancelled
            && requestId === studioLoadRequestRef.current
            && studioSelectionRef.current === entryId
            && response.ok
            && typeof payload?.content === "string"
          ) {
            setStudioDraft(payload.content);
            setStudioDraftValidation(payload && typeof payload === "object" ? payload : null);
          }
          return;
        }
        if (selectedStudioEntry.entityType === "skill") {
          const response = await apiFetch(`${API_URL}/api/skills/${encodeURIComponent(selectedStudioEntry.name)}/source`);
          const payload = await response.json().catch(() => null);
          if (
            !cancelled
            && requestId === studioLoadRequestRef.current
            && studioSelectionRef.current === entryId
            && response.ok
            && typeof payload?.content === "string"
          ) {
            setStudioDraft(payload.content);
            setStudioDraftValidation(payload && typeof payload === "object" ? payload : null);
          }
        }
      } catch {
        if (!cancelled && requestId === studioLoadRequestRef.current && studioSelectionRef.current === entryId) {
          setStudioStatus(`Using generated draft for ${selectedStudioEntry.name}`);
        }
      }
    };
    void loadStudioSource();
    return () => {
      cancelled = true;
    };
  }, [selectedStudioEntry?.id, studioOpen]);
}
