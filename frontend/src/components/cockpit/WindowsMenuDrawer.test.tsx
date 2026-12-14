import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { WindowsMenuDrawer, type WindowsMenuDrawerProps } from "./WindowsMenuDrawer";
import { CORE_PANE_IDS, COCKPIT_LAYOUTS, COCKPIT_PANES, type CockpitPaneId } from "./layouts";

function paneVisibility(overrides: Partial<Record<CockpitPaneId, boolean>> = {}): Record<CockpitPaneId, boolean> {
  const base = Object.fromEntries(COCKPIT_PANES.map((pane) => [pane.id, true])) as Record<CockpitPaneId, boolean>;
  return { ...base, ...overrides };
}

function drawerProps(overrides: Partial<WindowsMenuDrawerProps> = {}): WindowsMenuDrawerProps {
  return {
    onClose: vi.fn(),
    visiblePaneCount: COCKPIT_PANES.length,
    activeLayoutId: "default",
    onSelectLayout: vi.fn(),
    onResetWorkspace: vi.fn(),
    onSaveWorkspace: vi.fn(),
    onShowAll: vi.fn(),
    onHideNonCore: vi.fn(),
    paneVisibility: paneVisibility(),
    onTogglePane: vi.fn(),
    onFocusPane: vi.fn(),
    ...overrides,
  };
}

function layoutButtons(): HTMLElement[] {
  return Array.from(document.querySelectorAll(".cockpit-layout-row button"));
}

function paneRow(label: string): HTMLElement {
  const row = Array.from(document.querySelectorAll(".cockpit-windows-menu-row"))
    .find((element) => element.querySelector(".cockpit-windows-menu-toggle")?.textContent?.includes(label));
  expect(row).toBeDefined();
  return row as HTMLElement;
}

describe("WindowsMenuDrawer", () => {
  it("renders the drawer with the visible pane count and every pane row", () => {
    render(<WindowsMenuDrawer {...drawerProps()} />);

    expect(screen.getByRole("dialog", { name: "Workspace windows" })).toBeInTheDocument();
    expect(screen.getByText(`${COCKPIT_PANES.length}/${COCKPIT_PANES.length} visible`)).toBeInTheDocument();
    for (const pane of COCKPIT_PANES) {
      expect(screen.getByText(pane.label)).toBeInTheDocument();
    }
    for (const group of ["Core", "Guardian", "Operator", "Continuity"]) {
      expect(screen.getByText(group)).toBeInTheDocument();
    }
    expect(screen.getByText("Layout")).toBeInTheDocument();
  });

  it("marks the active layout and reports layout selection", () => {
    const onSelectLayout = vi.fn();
    render(<WindowsMenuDrawer {...drawerProps({ activeLayoutId: "focus", onSelectLayout })} />);

    const buttons = layoutButtons();
    const focusButton = buttons.find((button) => button.textContent === COCKPIT_LAYOUTS.focus.label);
    expect(focusButton).toBeDefined();
    expect(focusButton?.className).toContain("cockpit-action--active");
    const defaultButton = buttons.find((button) => button.textContent === COCKPIT_LAYOUTS.default.label);
    expect(defaultButton?.className).not.toContain("cockpit-action--active");

    fireEvent.click(focusButton as Element);
    expect(onSelectLayout).toHaveBeenCalledWith("focus");
  });

  it("offers reset and save workspace controls in the layout row", () => {
    const onResetWorkspace = vi.fn();
    const onSaveWorkspace = vi.fn();
    render(<WindowsMenuDrawer {...drawerProps({ onResetWorkspace, onSaveWorkspace })} />);

    fireEvent.click(screen.getByRole("button", { name: "Reset view" }));
    expect(onResetWorkspace).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Save view" }));
    expect(onSaveWorkspace).toHaveBeenCalledTimes(1);
  });

  it("toggles pane visibility and focuses panes through their row controls", () => {
    const onTogglePane = vi.fn();
    const onFocusPane = vi.fn();
    const hiddenPane = COCKPIT_PANES.find((pane) => pane.id === "sessions_pane")!;
    render(<WindowsMenuDrawer {...drawerProps({
      onTogglePane,
      onFocusPane,
      paneVisibility: paneVisibility({ [hiddenPane.id]: false }),
      visiblePaneCount: COCKPIT_PANES.length - 1,
    })} />);

    const row = paneRow(hiddenPane.label);
    const toggle = row.querySelector(".cockpit-windows-menu-toggle") as HTMLElement;
    expect(toggle.className).not.toContain("active");
    expect(toggle.textContent).toContain("□");

    fireEvent.click(toggle);
    expect(onTogglePane).toHaveBeenCalledWith(hiddenPane.id);

    const visiblePane = COCKPIT_PANES.find((pane) => pane.id === "goals_pane")!;
    const visibleRow = paneRow(visiblePane.label);
    const visibleToggle = visibleRow.querySelector(".cockpit-windows-menu-toggle") as HTMLElement;
    expect(visibleToggle.className).toContain("active");
    expect(visibleToggle.textContent).toContain("■");

    fireEvent.click(visibleRow.querySelector(".cockpit-windows-menu-focus") as Element);
    expect(onFocusPane).toHaveBeenCalledWith(visiblePane.id);
  });

  it("reports the toolbar and header actions", () => {
    const onShowAll = vi.fn();
    const onHideNonCore = vi.fn();
    const onResetWorkspace = vi.fn();
    const onClose = vi.fn();
    render(<WindowsMenuDrawer {...drawerProps({ onShowAll, onHideNonCore, onResetWorkspace, onClose })} />);

    fireEvent.click(screen.getByRole("button", { name: "Show all" }));
    expect(onShowAll).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Hide non-core" }));
    expect(onHideNonCore).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Reset workspace" }));
    expect(onResetWorkspace).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Close windows menu" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("marks only the core panes with the core badge", () => {
    render(<WindowsMenuDrawer {...drawerProps()} />);

    const coreRows = Array.from(document.querySelectorAll(".cockpit-windows-menu-row"))
      .filter((row) => row.querySelector(".cockpit-windows-menu-core"));
    expect(coreRows).toHaveLength(CORE_PANE_IDS.length);
    for (const pane of COCKPIT_PANES.filter((item) => CORE_PANE_IDS.includes(item.id))) {
      expect(paneRow(pane.label).querySelector(".cockpit-windows-menu-core")?.textContent).toBe("core");
    }
    const sessionsRow = paneRow("Sessions");
    expect(sessionsRow.querySelector(".cockpit-windows-menu-core")).toBeNull();
  });
});