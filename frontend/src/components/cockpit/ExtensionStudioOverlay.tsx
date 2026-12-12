import type { CapabilityAction, ExtensionPackageInfo } from "./cockpitViewTypes";
import type { WorkflowRunRecord } from "./inspector";
import { formatCapabilityAction, formatLifecyclePlanSummary } from "./cockpitViewHelpers";
import { formatExtensionCompatibilityLabel, formatExtensionDiagnosticsSummary } from "./cockpitViewShared";
import type { ExtensionStudioState } from "../../hooks/useExtensionStudio";

export interface ExtensionStudioOverlayProps {
  studio: ExtensionStudioState;
  extensionPackages: ExtensionPackageInfo[];
  queueComposerDraft: (message: string) => void;
  runCapabilityActions: (
    actions: CapabilityAction[],
    label: string,
    workflow?: WorkflowRunRecord | null,
  ) => Promise<void>;
}

// Extension studio overlay: the full state/actions surface comes from
// useExtensionStudio (hook-as-part-of-move), so this component consumes one
// typed hook-state prop instead of an inferred ~40-50-prop interface. The two
// local consts below preserve the original local-const narrowing semantics of
// the moved JSX (property paths do not narrow inside JSX callbacks).
export function ExtensionStudioOverlay({
  studio,
  extensionPackages,
  queueComposerDraft,
  runCapabilityActions,
}: ExtensionStudioOverlayProps) {
  const { selectedStudioEntry, selectedExtensionToggleAction } = studio;

  return (

        <div className="cockpit-overlay-backdrop" onClick={() => studio.setStudioOpen(false)}>
          <section
            className="cockpit-palette cockpit-studio"
            onClick={(event) => event.stopPropagation()}
            aria-label="Extension studio"
          >
            <div className="cockpit-window-header">
              <div className="cockpit-window-header-main">
                <div className="cockpit-window-title">Extension studio</div>
                <div className="cockpit-window-meta">
                  validate, repair, and author extension packages, workflows, skills, and MCP config from one workspace
                </div>
              </div>
              <div className="cockpit-window-controls">
                <div className="cockpit-window-meta">
                  {selectedStudioEntry
                    ? `${selectedStudioEntry.entityType.replace(/_/g, " ")} · ${selectedStudioEntry.availability}`
                    : "package lifecycle · install / validate"}
                </div>
                <button
                  type="button"
                  className="cockpit-window-control cockpit-window-control--close"
                  title="Close extension studio"
                  aria-label="Close extension studio"
                  onClick={() => studio.setStudioOpen(false)}
                >
                  x
                </button>
              </div>
            </div>
            <div className="cockpit-studio-shell">
              <aside className="cockpit-studio-sidebar">
                <div className="cockpit-operator-row">
                  <span className="cockpit-key">extensions</span>
                  <span className="cockpit-operator-link">{studio.studioEntries.length} loaded</span>
                </div>
                <div className="cockpit-studio-sidebar-group">
                  <div className="cockpit-operator-row">
                    <span className="cockpit-key">new skill pack</span>
                    <span className="cockpit-row-age">workspace scaffold</span>
                  </div>
                  <input
                    className="cockpit-input"
                    aria-label="New extension package name"
                    value={studio.studioScaffoldName}
                    onChange={(event) => studio.setStudioScaffoldName(event.target.value)}
                    placeholder="research-pack"
                  />
                  <input
                    className="cockpit-input"
                    aria-label="New extension display name"
                    value={studio.studioScaffoldDisplayName}
                    onChange={(event) => studio.setStudioScaffoldDisplayName(event.target.value)}
                    placeholder="Research Pack"
                  />
                  <div className="cockpit-feedback-row">
                    <button
                      className="cockpit-feedback-button"
                      onClick={() => void studio.scaffoldStudioSkillPack()}
                      disabled={
                        !studio.studioScaffoldName.trim()
                        || studio.studioBusy === "extension-scaffold"
                        || studio.studioBusy === "extension-install"
                        || studio.studioBusy === "extension-validate"
                        || studio.studioBusy === "extension-update"
                      }
                    >
                      Scaffold skill pack
                    </button>
                  </div>
                </div>
                <div className="cockpit-studio-sidebar-group">
                  <div className="cockpit-operator-row">
                    <span className="cockpit-key">package path</span>
                    <span className="cockpit-row-age">install / validate</span>
                  </div>
                  <input
                    className="cockpit-input"
                    aria-label="Extension package path"
                    value={studio.studioExtensionPath}
                    onChange={(event) => {
                      studio.setStudioExtensionPath(event.target.value);
                      studio.setStudioPackagePreview(null);
                      studio.setStudioPackageStatus(null);
                    }}
                    placeholder="/path/to/extension-pack"
                  />
                  <div className="cockpit-feedback-row">
                    <button
                      className="cockpit-feedback-button"
                      onClick={() => void studio.validateStudioExtensionPath()}
                      disabled={
                        studio.studioBusy === "extension-validate"
                        || studio.studioBusy === "extension-install"
                        || studio.studioBusy === "extension-update"
                      }
                    >
                      Validate path
                    </button>
                    <button
                      className="cockpit-feedback-button"
                      onClick={() => void (
                        studio.studioPackageAction.key === "update"
                          ? studio.updateStudioExtensionPath()
                          : studio.installStudioExtensionPath()
                      )}
                      disabled={
                        studio.studioPackageAction.disabled
                        || studio.studioBusy === "extension-install"
                        || studio.studioBusy === "extension-validate"
                        || studio.studioBusy === "extension-update"
                      }
                    >
                      {studio.studioPackageAction.label}
                    </button>
                  </div>
                  {studio.studioPackageStatus ? (
                    <div className="cockpit-sublist-item">{studio.studioPackageStatus}</div>
                  ) : null}
                  {studio.studioPackagePreview ? (
                    <>
                      <div className="cockpit-sublist-item">
                        {formatLifecyclePlanSummary(studio.studioPackagePreview)
                          ?? `${studio.studioPackagePreview.display_name} · ${studio.studioPackagePreview.version ?? "unknown version"}`}
                      </div>
                      {formatExtensionCompatibilityLabel(studio.studioPackagePreview.compatibility) ? (
                        <div className="cockpit-sublist-item">
                          {formatExtensionCompatibilityLabel(studio.studioPackagePreview.compatibility)}
                        </div>
                      ) : null}
                      {formatExtensionDiagnosticsSummary(studio.studioPackagePreview.diagnostics_summary) ? (
                        <div className="cockpit-sublist-item">
                          {formatExtensionDiagnosticsSummary(studio.studioPackagePreview.diagnostics_summary)}
                        </div>
                      ) : null}
                    </>
                  ) : null}
                </div>
                {studio.studioSidebarSections.packages.map((group) => (
                  <div key={group.extension.id} className="cockpit-studio-sidebar-group">
                    <div className="cockpit-operator-row">
                      <span className="cockpit-key">{group.extension.display_name}</span>
                      <span className="cockpit-row-age">{group.extension.location}</span>
                    </div>
                    <div className="cockpit-list cockpit-list--palette">
                      {group.entries.map((entry) => (
                        <button
                          key={entry.id}
                          type="button"
                          className={`cockpit-sublist-button ${selectedStudioEntry?.id === entry.id ? "active" : ""}`}
                          onClick={() => studio.setStudioSelectedId(entry.id)}
                        >
                          <span>{entry.entityType === "extension_manifest" ? "manifest.yaml" : entry.name}</span>
                          <span className="cockpit-row-age">
                            {entry.entityType === "workflow_definition"
                              ? "workflow"
                              : entry.entityType === "extension_manifest"
                                ? "manifest"
                                : entry.entityType}
                          </span>
                        </button>
                      ))}
                    </div>
                  </div>
                ))}
                {studio.studioSidebarSections.standalone.length ? (
                  <div className="cockpit-studio-sidebar-group">
                    <div className="cockpit-operator-row">
                      <span className="cockpit-key">standalone</span>
                      <span className="cockpit-row-age">{studio.studioSidebarSections.standalone.length}</span>
                    </div>
                    <div className="cockpit-list cockpit-list--palette">
                      {studio.studioSidebarSections.standalone.map((entry) => (
                        <button
                          key={entry.id}
                          type="button"
                          className={`cockpit-sublist-button ${selectedStudioEntry?.id === entry.id ? "active" : ""}`}
                          onClick={() => studio.setStudioSelectedId(entry.id)}
                        >
                          <span>{entry.name}</span>
                          <span className="cockpit-row-age">{entry.entityType === "workflow_definition" ? "workflow" : entry.entityType}</span>
                        </button>
                      ))}
                    </div>
                  </div>
                ) : null}
              </aside>
              <div className="cockpit-studio-main">
                {selectedStudioEntry ? (
                <div className="cockpit-inspector">
                  <div className="cockpit-inspector-title">{selectedStudioEntry.name}</div>
                  <div className="cockpit-inspector-meta">{selectedStudioEntry.meta}</div>
                  <div className="cockpit-inspector-body">{selectedStudioEntry.summary}</div>
                  <div className="cockpit-chip-row">
                    <span className="cockpit-chip">{selectedStudioEntry.availability}</span>
                    {selectedStudioEntry.packageDisplayName ? (
                      <span className="cockpit-chip">
                        {selectedStudioEntry.packageDisplayName}
                        {selectedStudioEntry.packageVersion ? ` · ${selectedStudioEntry.packageVersion}` : ""}
                      </span>
                    ) : null}
                    {selectedStudioEntry.packageLocation ? (
                      <span className="cockpit-chip">
                        {selectedStudioEntry.packageLocation}
                        {selectedStudioEntry.packageTrust ? ` · ${selectedStudioEntry.packageTrust}` : ""}
                      </span>
                    ) : null}
                    {typeof selectedStudioEntry.entity.details.file_path === "string" && selectedStudioEntry.entity.details.file_path
                      ? <span className="cockpit-chip">{String(selectedStudioEntry.entity.details.file_path)}</span>
                      : null}
                    {typeof selectedStudioEntry.entity.details.url === "string" && selectedStudioEntry.entity.details.url
                      ? <span className="cockpit-chip">{String(selectedStudioEntry.entity.details.url)}</span>
                      : null}
                  </div>
                  <div className="cockpit-feedback-row">
                    <button
                      className="cockpit-feedback-button"
                      onClick={() => void studio.refreshStudioValidation()}
                      disabled={studio.studioBusy === "validation" || selectedStudioEntry.validationSupported === false}
                    >
                      {selectedStudioEntry.entityType === "mcp"
                        ? "Validate config"
                        : selectedStudioEntry.entityType === "extension_manifest"
                          ? "Validate manifest"
                          : "Refresh validation"}
                    </button>
                    <button
                      className="cockpit-feedback-button"
                      onClick={() => void studio.saveStudioDraft()}
                      disabled={studio.studioBusy === "save" || selectedStudioEntry.saveSupported === false}
                    >
                      {selectedStudioEntry.entityType === "mcp"
                        ? "Save config"
                        : selectedStudioEntry.entityType === "extension_manifest"
                          ? "Save manifest"
                          : "Save draft"}
                    </button>
                    {selectedStudioEntry.entityType !== "mcp" && selectedStudioEntry.entityType !== "extension_manifest" ? (
                      <button
                        className="cockpit-feedback-button"
                        onClick={() => queueComposerDraft(studio.studioDraft)}
                      >
                        Queue authoring draft
                      </button>
                    ) : null}
                    {studio.studioRecommendedActions.length ? (
                      <button
                        className="cockpit-feedback-button"
                        onClick={() => void runCapabilityActions(studio.studioRecommendedActions, selectedStudioEntry.name)}
                      >
                        Run repairs
                      </button>
                    ) : null}
                    {selectedStudioEntry.entityType === "extension_manifest" && selectedExtensionToggleAction ? (
                      <button
                        className="cockpit-feedback-button"
                        onClick={() => void studio.setSelectedExtensionEnabled(selectedExtensionToggleAction.nextEnabled)}
                        disabled={studio.studioBusy === "extension-enable" || studio.studioBusy === "extension-disable"}
                      >
                        {selectedExtensionToggleAction.label}
                      </button>
                    ) : null}
                    {selectedStudioEntry.entityType === "extension_manifest" && studio.selectedExtensionPackage?.metadata_supported ? (
                      <button
                        className="cockpit-feedback-button"
                        onClick={() => void studio.saveSelectedExtensionMetadata()}
                        disabled={studio.studioBusy === "extension-configure"}
                      >
                        Save metadata
                      </button>
                    ) : null}
                    {selectedStudioEntry.entityType === "extension_manifest" && studio.selectedExtensionPackage?.removable ? (
                      <button
                        className="cockpit-feedback-button"
                        onClick={() => void studio.removeSelectedExtension()}
                        disabled={studio.studioBusy === "extension-remove"}
                      >
                        Remove package
                      </button>
                    ) : null}
                    <button
                      className="cockpit-feedback-button"
                      onClick={() => studio.setStudioOpen(false)}
                    >
                      Close
                    </button>
                  </div>
                  {studio.studioStatus && (
                    <div className="cockpit-sublist-item">{studio.studioStatus}</div>
                  )}
                  <div className="cockpit-inspector-stack">
                    <div className="cockpit-inspector-stack-row">
                      <div className="cockpit-key">doctor plan</div>
                      <div className="cockpit-value">
                        {studio.studioPreflight
                          ? `${studio.studioPreflight.ready ? "ready" : "blocked"} · ${studio.studioPreflight.blocking_reasons.join(" · ") || "no blockers"}`
                          : selectedStudioEntry.entityType === "extension_manifest"
                            ? "Manage install state, metadata, and manifest integrity from one package surface."
                            : selectedStudioEntry.entityType === "skill"
                              ? "Use validation to check draft syntax and current runtime blockers."
                            : "Run validation to capture a current plan."}
                      </div>
                    </div>
                    {selectedStudioEntry.entityType === "extension_manifest" && studio.selectedExtensionPackage ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">package state</div>
                        <div className="cockpit-value">
                          {studio.selectedExtensionPackage.status}
                          {studio.selectedExtensionPackage.version ? ` · ${studio.selectedExtensionPackage.version}` : ""}
                          {studio.selectedExtensionPackage.version_line ? ` · line ${studio.selectedExtensionPackage.version_line}` : ""}
                          {studio.selectedExtensionPackage.enabled_scope !== "none"
                            ? ` · ${studio.selectedExtensionPackage.enabled === false ? "disabled" : "enabled"}`
                            : ""}
                          {studio.selectedExtensionPackage.toggleable_contribution_types.length
                            ? ` · toggles ${studio.selectedExtensionPackage.toggleable_contribution_types.join(", ")}`
                            : ""}
                          {studio.selectedExtensionPackage.passive_contribution_types.length
                            ? ` · passive ${studio.selectedExtensionPackage.passive_contribution_types.join(", ")}`
                            : ""}
                        </div>
                      </div>
                    ) : null}
                    {selectedStudioEntry.entityType === "extension_manifest" && studio.selectedExtensionPackage?.compatibility ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">compatibility</div>
                        <div className="cockpit-value">
                          {formatExtensionCompatibilityLabel(studio.selectedExtensionPackage.compatibility)}
                        </div>
                      </div>
                    ) : null}
                    {selectedStudioEntry.entityType === "extension_manifest" && studio.selectedExtensionPackage?.diagnostics_summary ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">diagnostics</div>
                        <div className="cockpit-value">
                          {formatExtensionDiagnosticsSummary(studio.selectedExtensionPackage.diagnostics_summary)}
                          {studio.selectedExtensionPackage.diagnostics_summary.highlighted_messages.length
                            ? ` · ${studio.selectedExtensionPackage.diagnostics_summary.highlighted_messages.join(" · ")}`
                            : ""}
                        </div>
                      </div>
                    ) : null}
                    {selectedStudioEntry.entityType === "extension_manifest" && studio.selectedExtensionPackage?.issues.length ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">doctor issues</div>
                        <div className="cockpit-value">
                          {studio.selectedExtensionPackage.issues.map((issue) => issue.message).join(" · ")}
                        </div>
                      </div>
                    ) : null}
                    {selectedStudioEntry.entityType === "extension_manifest" && studio.selectedExtensionPackage?.load_errors.length ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">load errors</div>
                        <div className="cockpit-value">
                          {studio.selectedExtensionPackage.load_errors.map((error) => error.message).join(" · ")}
                        </div>
                      </div>
                    ) : null}
                    {selectedStudioEntry.entityType === "extension_manifest" && studio.selectedExtensionPackage?.toggle_targets.length ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">toggle targets</div>
                        <div className="cockpit-value">
                          {studio.selectedExtensionPackage.toggle_targets
                            .map((target) => `${target.type.replace(/_/g, " ")} ${target.name}`)
                            .join(" · ")}
                        </div>
                      </div>
                    ) : null}
                    {selectedStudioEntry.entityType === "extension_manifest" && studio.selectedExtensionPackage?.metadata_supported ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">metadata scope</div>
                        <div className="cockpit-value">
                          {studio.selectedExtensionPackage.config_scope.replace(/_/g, " ")}
                          {studio.selectedExtensionPackage.publisher?.name
                            ? ` · publisher ${studio.selectedExtensionPackage.publisher.name}`
                            : ""}
                        </div>
                      </div>
                    ) : null}
                    {studio.studioDraftValidation ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">draft status</div>
                        <div className="cockpit-value">
                          {"valid" in studio.studioDraftValidation
                            ? studio.studioDraftValidation.valid === false
                              ? "invalid"
                              : "valid"
                            : "captured"}
                          {Array.isArray(studio.studioDraftValidation.missing_tools) && studio.studioDraftValidation.missing_tools.length
                            ? ` · tools ${studio.studioDraftValidation.missing_tools.join(", ")}`
                            : ""}
                          {Array.isArray(studio.studioDraftValidation.missing_skills) && studio.studioDraftValidation.missing_skills.length
                            ? ` · skills ${studio.studioDraftValidation.missing_skills.join(", ")}`
                            : ""}
                        </div>
                      </div>
                    ) : null}
                    {studio.studioDraftValidation && Array.isArray(studio.studioDraftValidation.errors) && studio.studioDraftValidation.errors.length > 0 ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">draft errors</div>
                        <div className="cockpit-value">
                          {studio.studioDraftValidation.errors.map((entry) => {
                            if (!entry || typeof entry !== "object" || Array.isArray(entry)) return "";
                            const record = entry as Record<string, unknown>;
                            return typeof record.message === "string" ? record.message : JSON.stringify(record);
                          }).filter(Boolean).join(" · ")}
                        </div>
                      </div>
                    ) : null}
                    {studio.studioPreflight?.autorepair_actions?.length ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">safe actions</div>
                        <div className="cockpit-value">
                          {studio.studioPreflight.autorepair_actions.map((action) => formatCapabilityAction(action)).join(" · ")}
                        </div>
                      </div>
                    ) : null}
                    {studio.studioPreflight?.recommended_actions?.length ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">manual actions</div>
                        <div className="cockpit-value">
                          {studio.studioPreflight.recommended_actions.map((action) => formatCapabilityAction(action)).join(" · ")}
                        </div>
                      </div>
                    ) : null}
                    {studio.studioWorkflowErrors.length > 0 ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">load errors</div>
                        <div className="cockpit-value">
                          {studio.studioWorkflowErrors.map((entry) => entry.message).join(" · ")}
                        </div>
                      </div>
                    ) : null}
                    {studio.studioMcpTestResult ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">mcp test</div>
                        <div className="cockpit-value">
                          {typeof studio.studioMcpTestResult.status === "string" ? studio.studioMcpTestResult.status : "result"}
                          {typeof studio.studioMcpTestResult.tool_count === "number"
                            ? ` · ${studio.studioMcpTestResult.tool_count} tools`
                            : ""}
                          {typeof studio.studioMcpTestResult.message === "string"
                            ? ` · ${studio.studioMcpTestResult.message}`
                            : ""}
                        </div>
                      </div>
                    ) : null}
                  </div>
                  {selectedStudioEntry.entityType === "mcp" ? (
                    <div className="cockpit-studio-form">
                      <label className="cockpit-key" htmlFor="studio-mcp-url">mcp url</label>
                      <input
                        id="studio-mcp-url"
                        className="cockpit-input"
                        value={studio.studioMcpUrl}
                        onChange={(event) => studio.setStudioMcpUrl(event.target.value)}
                        placeholder="http://host.docker.internal:9001/mcp"
                        disabled={studio.studioMcpReadOnly}
                      />
                      <label className="cockpit-key" htmlFor="studio-mcp-description">description</label>
                      <input
                        id="studio-mcp-description"
                        className="cockpit-input"
                        value={studio.studioMcpDescription}
                        onChange={(event) => studio.setStudioMcpDescription(event.target.value)}
                        placeholder="What this MCP server provides"
                        disabled={studio.studioMcpReadOnly}
                      />
                    </div>
                  ) : (
                    <div className="cockpit-studio-form">
                      <label className="cockpit-key" htmlFor="studio-authoring-draft">
                        {selectedStudioEntry.entityType === "extension_manifest" ? "manifest draft" : "authoring draft"}
                      </label>
                      <textarea
                        id="studio-authoring-draft"
                        className="cockpit-input cockpit-studio-textarea"
                        value={studio.studioDraft}
                        onChange={(event) => studio.setStudioDraft(event.target.value)}
                      />
                      {selectedStudioEntry.entityType === "extension_manifest" && studio.selectedExtensionPackage?.metadata_supported ? (
                        <>
                          <label className="cockpit-key" htmlFor="studio-extension-config">package metadata</label>
                          <textarea
                            id="studio-extension-config"
                            className="cockpit-input cockpit-studio-textarea cockpit-studio-textarea--compact"
                            value={studio.studioExtensionConfigDraft}
                            onChange={(event) => {
                              studio.setStudioExtensionConfigDraft(event.target.value);
                              studio.setStudioExtensionConfigDirty(true);
                            }}
                          />
                        </>
                      ) : null}
                    </div>
                  )}
                </div>
                ) : (
                  <div className="cockpit-inspector">
                    <div className="cockpit-inspector-title">Extension packages</div>
                    <div className="cockpit-inspector-meta">install, validate, and inspect lifecycle state</div>
                    <div className="cockpit-inspector-body">
                      Enter a local package path to validate or install a new extension. Installed packages appear in the left sidebar with manifest-backed lifecycle controls.
                    </div>
                    <div className="cockpit-inspector-stack">
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">loaded packages</div>
                        <div className="cockpit-value">{extensionPackages.length}</div>
                      </div>
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">workspace packages</div>
                        <div className="cockpit-value">
                          {extensionPackages.filter((item) => item.location === "workspace").length}
                        </div>
                      </div>
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">doctor state</div>
                        <div className="cockpit-value">
                          {extensionPackages.filter((item) => item.status === "degraded").length} degraded
                        </div>
                      </div>
                    </div>
                  </div>
                )}
              </div>
            </div>
          </section>
        </div>
  );
}
