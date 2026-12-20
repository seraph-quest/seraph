import { beforeEach, describe, expect, it, vi } from "vitest";
import { getDefaultPaneVisibility } from "../components/cockpit/layouts";

const { localStorageMock } = vi.hoisted(() => {
  let store: Record<string, string> = {};
  const mock = {
    getItem: vi.fn((key: string) => store[key] ?? null),
    setItem: vi.fn((key: string, value: string) => {
      store[key] = value;
    }),
    removeItem: vi.fn((key: string) => {
      delete store[key];
    }),
    clear: vi.fn(() => {
      store = {};
    }),
  };
  Object.defineProperty(globalThis, "localStorage", { value: mock, configurable: true });
  return { localStorageMock: mock };
});

import { useCockpitLayoutStore } from "./cockpitLayoutStore";

describe("cockpitLayoutStore", () => {
  beforeEach(() => {
    localStorageMock.clear();
    vi.clearAllMocks();
    useCockpitLayoutStore.setState({
      activeSection: "home",
      activeLayoutId: "default",
      inspectorVisible: true,
      paneVisibility: getDefaultPaneVisibility("default"),
      savedPaneVisibility: {
        default: getDefaultPaneVisibility("default"),
      },
    });
  });

  it("starts on the default layout", () => {
    expect(useCockpitLayoutStore.getState().activeSection).toBe("home");
    expect(useCockpitLayoutStore.getState().activeLayoutId).toBe("default");
    expect(useCockpitLayoutStore.getState().inspectorVisible).toBe(true);
    expect(useCockpitLayoutStore.getState().paneVisibility.sessions_pane).toBe(true);
  });

  it("persists the active workspace section without changing pane layout", () => {
    useCockpitLayoutStore.getState().setActiveSection("library");

    expect(useCockpitLayoutStore.getState().activeSection).toBe("library");
    expect(useCockpitLayoutStore.getState().paneVisibility.sessions_pane).toBe(true);
  });

  it("switches to a saved preset and loads its pane visibility", () => {
    useCockpitLayoutStore.getState().setLayout("focus");

    expect(useCockpitLayoutStore.getState().activeLayoutId).toBe("focus");
    expect(useCockpitLayoutStore.getState().inspectorVisible).toBe(false);
    expect(useCockpitLayoutStore.getState().paneVisibility.sessions_pane).toBe(false);
    expect(useCockpitLayoutStore.getState().paneVisibility.operator_timeline_pane).toBe(true);
    expect(useCockpitLayoutStore.getState().paneVisibility.presence_pane).toBe(true);
  });

  it("toggles inspector visibility independently from the active layout", () => {
    useCockpitLayoutStore.getState().setLayout("review");
    useCockpitLayoutStore.getState().toggleInspector();

    expect(useCockpitLayoutStore.getState().activeLayoutId).toBe("review");
    expect(useCockpitLayoutStore.getState().inspectorVisible).toBe(false);
    expect(useCockpitLayoutStore.getState().paneVisibility.inspector_pane).toBe(false);
  });

  it("persists pane visibility changes for the active layout", () => {
    useCockpitLayoutStore.getState().setPaneVisible("presence_pane", false);

    expect(useCockpitLayoutStore.getState().paneVisibility.presence_pane).toBe(false);
    expect(useCockpitLayoutStore.getState().savedPaneVisibility.default?.presence_pane).toBe(false);
  });

  it("can hide non-core panes while keeping the core window set", () => {
    useCockpitLayoutStore.getState().hideNonCorePanes();

    expect(useCockpitLayoutStore.getState().paneVisibility.response_pane).toBe(true);
    expect(useCockpitLayoutStore.getState().paneVisibility.operator_timeline_pane).toBe(true);
    expect(useCockpitLayoutStore.getState().paneVisibility.conversation_pane).toBe(true);
    expect(useCockpitLayoutStore.getState().paneVisibility.audit_pane).toBe(false);
  });

  it("migrates legacy persisted layout state with missing pane visibility", async () => {
    const migrate = useCockpitLayoutStore.persist.getOptions().migrate;

    const migrated = (await migrate?.(
      {
        activeSection: "connections",
        activeLayoutId: "focus",
        inspectorVisible: false,
      },
      0,
    )) as {
      activeLayoutId: string;
      activeSection: string;
      inspectorVisible: boolean;
      paneVisibility: Record<string, boolean>;
      savedPaneVisibility: Record<string, Record<string, boolean>>;
    };

    expect(migrated?.activeLayoutId).toBe("focus");
    expect(migrated?.activeSection).toBe("connections");
    expect(migrated?.inspectorVisible).toBe(false);
    expect(migrated?.paneVisibility.sessions_pane).toBe(false);
    expect(migrated?.paneVisibility.inspector_pane).toBe(false);
    expect(migrated?.savedPaneVisibility.focus?.inspector_pane).toBe(false);
  });

  it("deliberately does not persist a Coach section across a reload (#1543)", async () => {
    useCockpitLayoutStore.getState().setActiveSection("coach");
    expect(useCockpitLayoutStore.getState().activeSection).toBe("coach");

    // The persisted snapshot normalizes the Coach section to Home.
    const raw = localStorageMock.getItem("seraph_cockpit_layout");
    expect(raw).not.toBeNull();
    const persisted = JSON.parse(raw ?? "{}") as { state?: { activeSection?: string } };
    expect(persisted.state?.activeSection).toBe("home");

    // A reload rehydrates Home, never Coach.
    await useCockpitLayoutStore.persist.rehydrate();
    expect(useCockpitLayoutStore.getState().activeSection).toBe("home");

    // Migration normalizes a legacy Coach value to Home as well.
    const migrate = useCockpitLayoutStore.persist.getOptions().migrate;
    const migrated = (await migrate?.({ activeSection: "coach", activeLayoutId: "default" }, 0)) as {
      activeSection: string;
    };
    expect(migrated.activeSection).toBe("home");
  });

  it("resets to the default layout with inspector visible", () => {
    useCockpitLayoutStore.setState({
      activeLayoutId: "focus",
      inspectorVisible: false,
      paneVisibility: {
        ...getDefaultPaneVisibility("focus"),
        inspector_pane: false,
      },
    });

    useCockpitLayoutStore.getState().resetLayout();

    expect(useCockpitLayoutStore.getState().activeLayoutId).toBe("default");
    expect(useCockpitLayoutStore.getState().inspectorVisible).toBe(true);
    expect(useCockpitLayoutStore.getState().paneVisibility.sessions_pane).toBe(true);
  });
});
