import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { ExtensionStudioOverlay, type ExtensionStudioOverlayProps } from "./ExtensionStudioOverlay";
import type {
  ExtensionPackageInfo,
  ExtensionStudioEntry,
} from "./cockpitViewTypes";
import type { ExtensionStudioState } from "../../hooks/useExtensionStudio";

function studioState(overrides: Partial<ExtensionStudioState> = {}): ExtensionStudioState {
  return {
    studioOpen: true,
    setStudioOpen: vi.fn(),
    studioSelectedId: null,
    setStudioSelectedId: vi.fn(),
    studioDraft: "",
    setStudioDraft: vi.fn(),
    studioStatus: null,
    setStudioStatus: vi.fn(),
    studioPackageStatus: null,
    setStudioPackageStatus: vi.fn(),
    studioPackagePreview: null,
    setStudioPackagePreview: vi.fn(),
    studioBusy: null,
    setStudioBusy: vi.fn(),
    studioPreflight: null,
    setStudioPreflight: vi.fn(),
    studioWorkflowDiagnostics: null,
    setStudioWorkflowDiagnostics: vi.fn(),
    studioDraftValidation: null,
    setStudioDraftValidation: vi.fn(),
    studioMcpTestResult: null,
    setStudioMcpTestResult: vi.fn(),
    studioMcpUrl: "",
    setStudioMcpUrl: vi.fn(),
    studioMcpDescription: "",
    setStudioMcpDescription: vi.fn(),
    studioExtensionPath: "",
    setStudioExtensionPath: vi.fn(),
    studioScaffoldName: "",
    setStudioScaffoldName: vi.fn(),
    studioScaffoldDisplayName: "",
    setStudioScaffoldDisplayName: vi.fn(),
    studioExtensionConfigDraft: "{}",
    setStudioExtensionConfigDraft: vi.fn(),
    studioExtensionConfigDirty: false,
    setStudioExtensionConfigDirty: vi.fn(),
    extensionPackagesById: new Map(),
    studioEntries: [],
    selectedStudioEntry: null,
    selectedExtensionPackage: null,
    studioMcpReadOnly: false,
    selectedExtensionToggleAction: null,
    studioRecommendedActions: [],
    studioPackageAction: { key: "install", label: "Install package", disabled: true },
    studioSidebarSections: { packages: [], standalone: [] },
    studioWorkflowErrors: [],
    studioEntryForWorkflowRun: () => null,
    handleExtensionLifecycleFailure: vi.fn(async () => false),
    openExtensionStudio: vi.fn(),
    openExtensionStudioForEntity: vi.fn(),
    refreshStudioValidation: vi.fn(async () => {}),
    saveStudioDraft: vi.fn(async () => {}),
    saveStudioMcpConfig: vi.fn(async () => {}),
    validateStudioExtensionPath: vi.fn(async () => {}),
    scaffoldStudioSkillPack: vi.fn(async () => {}),
    installStudioExtensionPath: vi.fn(async () => {}),
    updateStudioExtensionPath: vi.fn(async () => {}),
    setSelectedExtensionEnabled: vi.fn(async () => {}),
    saveSelectedExtensionMetadata: vi.fn(async () => {}),
    removeSelectedExtension: vi.fn(async () => {}),
    ...overrides,
  };
}

function studioEntry(overrides: Partial<ExtensionStudioEntry> = {}): ExtensionStudioEntry {
  return {
    id: "workflow:review",
    entityType: "workflow_definition",
    name: "review",
    summary: "Review summary",
    availability: "ready",
    meta: "medium risk · 2 steps",
    entity: {
      entityType: "workflow_definition",
      name: "review",
      meta: "",
      summary: "",
      details: {},
    },
    ...overrides,
  };
}

function extensionPackage(overrides: Partial<ExtensionPackageInfo> = {}): ExtensionPackageInfo {
  return {
    id: "pkg-1",
    display_name: "Research Pack",
    version: "1.0.0",
    kind: "capability-pack",
    trust: "reviewed",
    source: "workspace",
    location: "workspace",
    status: "ready",
    issues: [],
    load_errors: [],
    toggle_targets: [],
    toggleable_contribution_types: [],
    passive_contribution_types: [],
    enable_supported: true,
    disable_supported: true,
    removable: true,
    enabled_scope: "extension",
    configurable: true,
    metadata_supported: true,
    config_scope: "extension",
    config: {},
    contributions: [],
    studio_files: [],
    ...overrides,
  };
}

function overlayProps(overrides: Partial<ExtensionStudioOverlayProps> = {}): ExtensionStudioOverlayProps {
  return {
    studio: studioState(),
    extensionPackages: [],
    queueComposerDraft: vi.fn(),
    runCapabilityActions: vi.fn(async () => {}),
    ...overrides,
  };
}

function renderOverlay(overrides: Partial<ExtensionStudioOverlayProps> = {}) {
  const props = overlayProps(overrides);
  render(<ExtensionStudioOverlay {...props} />);
  return props;
}

describe("ExtensionStudioOverlay", () => {
  it("renders the studio header and closes from the close control or backdrop", () => {
    const props = overlayProps();
    const { container } = render(<ExtensionStudioOverlay {...props} />);
    const studio = screen.getByLabelText("Extension studio");
    expect(within(studio).getByText("Extension studio")).toBeInTheDocument();
    expect(studio).toHaveTextContent("package lifecycle · install / validate");

    fireEvent.click(within(studio).getByRole("button", { name: "Close extension studio" }));
    expect(props.studio.setStudioOpen).toHaveBeenCalledWith(false);

    const backdrop = container.querySelector(".cockpit-overlay-backdrop");
    expect(backdrop).not.toBeNull();
    fireEvent.click(backdrop as Element);
    expect(props.studio.setStudioOpen).toHaveBeenCalledTimes(2);
  });

  it("does not close when clicking inside the studio panel", () => {
    const props = renderOverlay();
    const studio = screen.getByLabelText("Extension studio");
    fireEvent.click(within(studio).getByText("Extension studio"));
    expect(props.studio.setStudioOpen).not.toHaveBeenCalled();
  });

  it("shows the selected entry type in the header meta", () => {
    renderOverlay({
      studio: studioState({
        selectedStudioEntry: studioEntry(),
        studioSelectedId: "workflow:review",
      }),
    });
    const studio = screen.getByLabelText("Extension studio");
    expect(studio).toHaveTextContent("workflow definition · ready");
  });

  it("scaffolds a new skill pack from the trimmed names and disables while busy", () => {
    const props = renderOverlay({
      studio: studioState({ studioScaffoldName: "  research-pack  ", studioScaffoldDisplayName: "Research Pack" }),
    });
    const studio = screen.getByLabelText("Extension studio");
    const scaffoldButton = within(studio).getByRole("button", { name: "Scaffold skill pack" });
    expect(scaffoldButton).not.toBeDisabled();
    fireEvent.click(scaffoldButton);
    expect(props.studio.scaffoldStudioSkillPack).toHaveBeenCalledTimes(1);

    cleanup();
    renderOverlay({
      studio: studioState({ studioScaffoldName: "research-pack", studioBusy: "extension-scaffold" }),
    });
    expect(screen.getByRole("button", { name: "Scaffold skill pack" })).toBeDisabled();
  });

  it("clears the package preview when the package path changes", () => {
    const props = renderOverlay();
    fireEvent.change(screen.getByLabelText("Extension package path"), { target: { value: "/tmp/pack" } });
    expect(props.studio.setStudioExtensionPath).toHaveBeenCalledWith("/tmp/pack");
    expect(props.studio.setStudioPackagePreview).toHaveBeenCalledWith(null);
    expect(props.studio.setStudioPackageStatus).toHaveBeenCalledWith(null);
  });

  it("validates, installs or updates the package path according to the lifecycle action", () => {
    const installProps = renderOverlay({
      studio: studioState({
        studioExtensionPath: "/tmp/pack",
        studioPackageAction: { key: "install", label: "Install package", disabled: false },
      }),
    });
    const studio = screen.getByLabelText("Extension studio");
    fireEvent.click(within(studio).getByRole("button", { name: "Validate path" }));
    expect(installProps.studio.validateStudioExtensionPath).toHaveBeenCalledTimes(1);
    fireEvent.click(within(studio).getByRole("button", { name: "Install package" }));
    expect(installProps.studio.installStudioExtensionPath).toHaveBeenCalledTimes(1);
    expect(installProps.studio.updateStudioExtensionPath).not.toHaveBeenCalled();

    cleanup();
    const updateProps = renderOverlay({
      studio: studioState({
        studioExtensionPath: "/tmp/pack",
        studioPackageAction: { key: "update", label: "Update package", disabled: false },
      }),
    });
    fireEvent.click(screen.getByRole("button", { name: "Update package" }));
    expect(updateProps.studio.updateStudioExtensionPath).toHaveBeenCalledTimes(1);
    expect(updateProps.studio.installStudioExtensionPath).not.toHaveBeenCalled();
  });

  it("disables package lifecycle buttons while a lifecycle action is busy", () => {
    renderOverlay({
      studio: studioState({
        studioBusy: "extension-install",
        studioPackageAction: { key: "install", label: "Install package", disabled: false },
      }),
    });
    expect(screen.getByRole("button", { name: "Validate path" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Install package" })).toBeDisabled();
  });

  it("renders the package status line and preview summary", () => {
    renderOverlay({
      studio: studioState({
        studioPackageStatus: "Research Pack is valid and installable",
        studioPackagePreview: {
          path: "/tmp/pack",
          extension_id: "pkg-1",
          display_name: "Research Pack",
          version: "1.0.0",
          ok: true,
          results: [],
          lifecycle_plan: {
            mode: "workspace_override",
            recommended_action: "install",
            install_allowed: true,
            update_supported: false,
            package_changed: true,
          },
        },
      }),
    });
    expect(screen.getByText("Research Pack is valid and installable")).toBeInTheDocument();
    expect(screen.getByText(/workspace override/)).toBeInTheDocument();
  });

  it("groups sidebar entries by package and standalone, selecting an entry updates the selection", () => {
    const pkg = extensionPackage();
    const manifestEntry = studioEntry({
      id: "extension:pkg-1",
      entityType: "extension_manifest",
      name: "Research Pack",
      extensionId: "pkg-1",
    });
    const workflowEntry = studioEntry();
    const standaloneEntry = studioEntry({
      id: "skill:writer",
      entityType: "skill",
      name: "writer",
    });
    const props = renderOverlay({
      studio: studioState({
        studioEntries: [workflowEntry, manifestEntry, standaloneEntry],
        selectedStudioEntry: workflowEntry,
        studioSelectedId: "workflow:review",
        studioSidebarSections: {
          packages: [{ extension: pkg, entries: [manifestEntry, workflowEntry] }],
          standalone: [standaloneEntry],
        },
      }),
    });
    const studio = screen.getByLabelText("Extension studio");
    expect(studio).toHaveTextContent("3 loaded");

    fireEvent.click(within(studio).getByRole("button", { name: /writer/ }));
    expect(props.studio.setStudioSelectedId).toHaveBeenCalledWith("skill:writer");

    fireEvent.click(within(studio).getByRole("button", { name: /manifest.yaml/ }));
    expect(props.studio.setStudioSelectedId).toHaveBeenCalledWith("extension:pkg-1");
  });

  it("marks the selected sidebar entry as active", () => {
    const entry = studioEntry();
    renderOverlay({
      studio: studioState({
        studioEntries: [entry],
        selectedStudioEntry: entry,
        studioSelectedId: entry.id,
        studioSidebarSections: { packages: [], standalone: [entry] },
      }),
    });
    const button = screen.getByRole("button", { name: /review/ });
    expect(button.className).toContain("active");
  });

  it("shows entry details, chips and per-entity-type validation and save labels", () => {
    const entry = studioEntry({
      entity: {
        entityType: "workflow_definition",
        name: "review",
        meta: "",
        summary: "",
        details: { file_path: "workflows/review.yaml", url: "http://localhost/mcp" },
      },
    });
    renderOverlay({
      studio: studioState({
        studioEntries: [entry],
        selectedStudioEntry: entry,
        studioSelectedId: entry.id,
      }),
    });
    const studio = screen.getByLabelText("Extension studio");
    expect(within(studio).getByText("review")).toBeInTheDocument();
    expect(within(studio).getByText("medium risk · 2 steps")).toBeInTheDocument();
    expect(within(studio).getByText("Review summary")).toBeInTheDocument();
    expect(within(studio).getAllByText("ready").length).toBeGreaterThan(0);
    expect(within(studio).getByText("workflows/review.yaml")).toBeInTheDocument();
    expect(within(studio).getByText("http://localhost/mcp")).toBeInTheDocument();
    expect(within(studio).getByRole("button", { name: "Refresh validation" })).toBeInTheDocument();
    expect(within(studio).getByRole("button", { name: "Save draft" })).toBeInTheDocument();
  });

  it("disables validation and save when the entry does not support them", () => {
    const entry = studioEntry({ saveSupported: false, validationSupported: false });
    renderOverlay({
      studio: studioState({
        studioEntries: [entry],
        selectedStudioEntry: entry,
        studioSelectedId: entry.id,
      }),
    });
    const studio = screen.getByLabelText("Extension studio");
    expect(within(studio).getByRole("button", { name: "Refresh validation" })).toBeDisabled();
    expect(within(studio).getByRole("button", { name: "Save draft" })).toBeDisabled();
  });

  it("queues the authoring draft and runs recommended repairs for authoring entries", async () => {
    const entry = studioEntry();
    const props = renderOverlay({
      studio: studioState({
        studioEntries: [entry],
        selectedStudioEntry: entry,
        studioSelectedId: entry.id,
        studioDraft: "steps: []",
        studioRecommendedActions: [{ type: "toggle_skill", label: "Enable writer", name: "writer" }],
      }),
    });
    const studio = screen.getByLabelText("Extension studio");
    fireEvent.click(within(studio).getByRole("button", { name: "Queue authoring draft" }));
    expect(props.queueComposerDraft).toHaveBeenCalledWith("steps: []");

    fireEvent.click(within(studio).getByRole("button", { name: "Run repairs" }));
    expect(props.runCapabilityActions).toHaveBeenCalledWith(
      [{ type: "toggle_skill", label: "Enable writer", name: "writer" }],
      "review",
    );
  });

  it("offers toggle, metadata and remove controls for manifest entries", () => {
    const pkg = extensionPackage({ enabled: true, enabled_scope: "extension" });
    const entry = studioEntry({
      id: "extension:pkg-1",
      entityType: "extension_manifest",
      name: "Research Pack",
      extensionId: "pkg-1",
    });
    const props = renderOverlay({
      studio: studioState({
        studioEntries: [entry],
        selectedStudioEntry: entry,
        selectedExtensionPackage: pkg,
        selectedExtensionToggleAction: { nextEnabled: false, label: "Disable extension" },
      }),
    });
    const studio = screen.getByLabelText("Extension studio");

    fireEvent.click(within(studio).getByRole("button", { name: "Disable extension" }));
    expect(props.studio.setSelectedExtensionEnabled).toHaveBeenCalledWith(false);

    fireEvent.click(within(studio).getByRole("button", { name: "Save metadata" }));
    expect(props.studio.saveSelectedExtensionMetadata).toHaveBeenCalledTimes(1);

    fireEvent.click(within(studio).getByRole("button", { name: "Remove package" }));
    expect(props.studio.removeSelectedExtension).toHaveBeenCalledTimes(1);

    expect(studio).toHaveTextContent("package state");
    expect(studio).toHaveTextContent("ready · 1.0.0");
    expect(studio).toHaveTextContent("metadata scope");
    expect(studio).toHaveTextContent("extension");
  });

  it("renders the MCP url and description form and disables it when read-only", () => {
    const entry = studioEntry({
      id: "mcp:docs",
      entityType: "mcp",
      name: "docs",
      entity: {
        entityType: "mcp",
        name: "docs",
        meta: "",
        summary: "",
        details: { url: "http://localhost:9001/mcp", description: "Docs server" },
      },
    });
    const editableProps = renderOverlay({
      studio: studioState({
        studioEntries: [entry],
        selectedStudioEntry: entry,
        studioSelectedId: entry.id,
        studioMcpUrl: "http://localhost:9001/mcp",
        studioMcpDescription: "Docs server",
        studioMcpReadOnly: false,
      }),
    });
    const urlInput = screen.getByLabelText("mcp url");
    expect(urlInput).not.toBeDisabled();
    fireEvent.change(urlInput, { target: { value: "http://other/mcp" } });
    expect(editableProps.studio.setStudioMcpUrl).toHaveBeenCalledWith("http://other/mcp");
    expect(within(screen.getByLabelText("Extension studio")).getByRole("button", { name: "Validate config" })).toBeInTheDocument();
    expect(within(screen.getByLabelText("Extension studio")).getByRole("button", { name: "Save config" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Queue authoring draft" })).not.toBeInTheDocument();

    cleanup();
    renderOverlay({
      studio: studioState({
        studioEntries: [entry],
        selectedStudioEntry: entry,
        studioSelectedId: entry.id,
        studioMcpReadOnly: true,
      }),
    });
    expect(screen.getByLabelText("mcp url")).toBeDisabled();
    expect(screen.getByLabelText("description")).toBeDisabled();
  });

  it("renders the authoring draft textarea and the manifest metadata textarea", () => {
    const pkg = extensionPackage({ metadata_supported: true });
    const entry = studioEntry({
      id: "extension:pkg-1",
      entityType: "extension_manifest",
      name: "Research Pack",
      extensionId: "pkg-1",
    });
    const props = renderOverlay({
      studio: studioState({
        studioEntries: [entry],
        selectedStudioEntry: entry,
        selectedExtensionPackage: pkg,
        studioDraft: "name: Research Pack",
        studioExtensionConfigDraft: '{"key": "value"}',
      }),
    });
    const draft = screen.getByLabelText("manifest draft");
    expect(draft).toHaveValue("name: Research Pack");
    fireEvent.change(draft, { target: { value: "name: Updated" } });
    expect(props.studio.setStudioDraft).toHaveBeenCalledWith("name: Updated");

    const metadata = screen.getByLabelText("package metadata");
    expect(metadata).toHaveValue('{"key": "value"}');
    fireEvent.change(metadata, { target: { value: '{"key": "updated"}' } });
    expect(props.studio.setStudioExtensionConfigDraft).toHaveBeenCalledWith('{"key": "updated"}');
    expect(props.studio.setStudioExtensionConfigDirty).toHaveBeenCalledWith(true);
  });

  it("renders the status rows for preflight, draft validation, workflow errors and MCP tests", () => {
    const entry = studioEntry();
    renderOverlay({
      studio: studioState({
        studioEntries: [entry],
        selectedStudioEntry: entry,
        studioSelectedId: entry.id,
        studioStatus: "review has draft validation errors",
        studioPreflight: {
          target_type: "workflow",
          name: "review",
          label: "review",
          description: "Review workflow",
          availability: "blocked",
          ready: false,
          can_autorepair: true,
          blocking_reasons: ["missing tool write_file"],
          autorepair_actions: [{ type: "toggle_skill", label: "Enable writer", name: "writer" }],
          recommended_actions: [],
        },
        studioDraftValidation: { valid: false, missing_tools: ["write_file"], errors: [{ message: "Draft schema issue" }] },
        studioWorkflowErrors: [{ file_path: "workflows/review.yaml", message: "Undeclared step tool" }],
        studioMcpTestResult: { status: "auth_required", tool_count: 3, message: "needs auth" },
      }),
    });
    const studio = screen.getByLabelText("Extension studio");
    expect(within(studio).getByText("review has draft validation errors")).toBeInTheDocument();
    expect(within(studio).getByText(/blocked · missing tool write_file/)).toBeInTheDocument();
    expect(within(studio).getByText(/invalid · tools write_file/)).toBeInTheDocument();
    expect(within(studio).getByText("Draft schema issue")).toBeInTheDocument();
    expect(within(studio).getByText("Undeclared step tool")).toBeInTheDocument();
    expect(within(studio).getByText(/auth_required · 3 tools · needs auth/)).toBeInTheDocument();
  });

  it("renders the empty package-lifecycle state with counts from the packages prop", () => {
    renderOverlay({
      extensionPackages: [
        extensionPackage({ id: "pkg-1", location: "workspace", status: "ready" }),
        extensionPackage({ id: "pkg-2", location: "bundle", status: "degraded" }),
      ],
    });
    const studio = screen.getByLabelText("Extension studio");
    expect(within(studio).getByText("Extension packages")).toBeInTheDocument();
    expect(within(studio).getByText("2")).toBeInTheDocument();
    expect(within(studio).getByText("1")).toBeInTheDocument();
    expect(studio).toHaveTextContent("1 degraded");
  });
});