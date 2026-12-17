import { fireEvent, render, screen, within } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { describe, expect, it, vi } from "vitest";

import { CockpitSectionNav } from "./CockpitSectionNav";

describe("CockpitSectionNav", () => {
  it("renders the 4 primary companion views by default and keeps Operator Console collapsed", () => {
    const onSelect = vi.fn();
    const onOpenSettings = vi.fn();
    render(
      <CockpitSectionNav
        activeSection="home"
        onSelect={onSelect}
        onOpenSettings={onOpenSettings}
      />,
    );

    const primary = screen.getByTestId("cockpit-primary-nav");
    expect(within(primary).getByRole("button", { name: "Today" })).toHaveAttribute("aria-current", "page");
    expect(within(primary).getByRole("button", { name: "Journal" })).toBeInTheDocument();
    expect(within(primary).getByRole("button", { name: "Reports" })).toBeInTheDocument();
    expect(within(primary).getByRole("button", { name: "Settings" })).toHaveAttribute("aria-pressed", "false");

    expect(screen.getByTestId("cockpit-operator-console-toggle")).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("cockpit-operator-console-drawer")).not.toBeInTheDocument();
    expect(screen.queryByTestId("cockpit-section-inbox")).not.toBeInTheDocument();
    expect(screen.queryByTestId("cockpit-section-work")).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId("cockpit-section-reports"));
    expect(onSelect).toHaveBeenCalledWith("reports");
    fireEvent.click(screen.getByTestId("cockpit-section-settings"));
    expect(onOpenSettings).toHaveBeenCalledTimes(1);
  });

  it("routes Journal to Library with zero Coach text when coachAvailable is false, and to Coach when true", () => {
    const onSelectOff = vi.fn();
    const { unmount } = render(
      <CockpitSectionNav activeSection="library" onSelect={onSelectOff} coachAvailable={false} />,
    );

    expect(screen.queryByText(/coach/i)).toBeNull();
    expect(screen.queryByRole("button", { name: /coach/i })).toBeNull();
    const journalOff = screen.getByTestId("cockpit-section-journal");
    expect(journalOff).toHaveAttribute("aria-current", "page");
    fireEvent.click(journalOff);
    expect(onSelectOff).toHaveBeenCalledWith("library");
    unmount();

    const onSelectOn = vi.fn();
    render(<CockpitSectionNav activeSection="coach" onSelect={onSelectOn} coachAvailable />);
    const journalOn = screen.getByTestId("cockpit-section-journal");
    expect(journalOn).toHaveAttribute("aria-current", "page");
    fireEvent.click(journalOn);
    expect(onSelectOn).toHaveBeenCalledWith("coach");
  });

  it("expands Operator Console to reveal Inbox, Work, Goals, Library, Connections, and Workspace windows", () => {
    const onSelect = vi.fn();
    const onOpenWorkspaceWindows = vi.fn();
    render(
      <CockpitSectionNav
        activeSection="home"
        onSelect={onSelect}
        onOpenWorkspaceWindows={onOpenWorkspaceWindows}
      />,
    );

    const toggle = screen.getByTestId("cockpit-operator-console-toggle");
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");

    const drawer = screen.getByTestId("cockpit-operator-console-drawer");
    for (const [id, label] of [
      ["inbox", "Inbox"],
      ["work", "Work"],
      ["goals", "Goals"],
      ["library", "Library"],
      ["connections", "Connections"],
    ] as const) {
      const btn = within(drawer).getByTestId(`cockpit-section-${id}`);
      expect(btn).toHaveTextContent(label);
      fireEvent.click(btn);
      expect(onSelect).toHaveBeenCalledWith(id);
    }

    const windowsBtn = within(drawer).getByTestId("cockpit-open-workspace-windows");
    expect(windowsBtn).toHaveTextContent("Workspace windows");
    fireEvent.click(windowsBtn);
    expect(onOpenWorkspaceWindows).toHaveBeenCalledTimes(1);

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("cockpit-operator-console-drawer")).not.toBeInTheDocument();
  });

  it("auto-expands uncontrolled Operator Console when activeSection is an operator section and still toggles cleanly", () => {
    const onSelect = vi.fn();
    render(<CockpitSectionNav activeSection="inbox" onSelect={onSelect} />);

    const toggle = screen.getByTestId("cockpit-operator-console-toggle");
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("cockpit-section-inbox")).toHaveAttribute("aria-current", "page");

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("cockpit-operator-console-drawer")).not.toBeInTheDocument();
  });

  it("keeps Journal highlighted with Coach off when Operator Console opens and collapses drawer when primary Journal is clicked", () => {
    const onSelect = vi.fn();
    const onToggleOperatorConsole = vi.fn();
    const { rerender } = render(
      <CockpitSectionNav
        activeSection="library"
        onSelect={onSelect}
        coachAvailable={false}
        operatorConsoleOpen
        onToggleOperatorConsole={onToggleOperatorConsole}
      />,
    );
    expect(screen.getByTestId("cockpit-section-journal")).toHaveAttribute("aria-current", "page");

    rerender(
      <CockpitSectionNav
        activeSection="inbox"
        onSelect={onSelect}
        coachAvailable={false}
        operatorConsoleOpen
        onToggleOperatorConsole={onToggleOperatorConsole}
      />,
    );
    fireEvent.click(screen.getByTestId("cockpit-section-journal"));
    expect(onToggleOperatorConsole).toHaveBeenCalledTimes(1);
    expect(onSelect).toHaveBeenCalledWith("library");
  });
});
