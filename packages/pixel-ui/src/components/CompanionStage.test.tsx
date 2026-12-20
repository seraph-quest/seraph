import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { CompanionState } from "../types";
import { COMPANION_STATE_LABELS } from "./primitives";
import { CompanionStage } from "./CompanionStage";

describe("CompanionStage", () => {
  it.each([
    CompanionState.Idle,
    CompanionState.Listening,
    CompanionState.Thinking,
    CompanionState.Speaking,
    CompanionState.Alert,
  ])("renders portrait, state badge, and activity pill for %s", (state) => {
    render(
      <CompanionStage
        state={state}
        activityLabel={`Activity: ${COMPANION_STATE_LABELS[state]}`}
      />,
    );

    const stage = screen.getByTestId("companion-stage");
    expect(stage).toHaveAttribute("data-state", state);
    expect(within(stage).getByText(COMPANION_STATE_LABELS[state])).toBeInTheDocument();
    expect(screen.getByTestId("companion-activity-pill")).toHaveTextContent(
      `Activity: ${COMPANION_STATE_LABELS[state]}`,
    );
    expect(
      stage.querySelector(`[data-companion-state="${state}"]`),
    ).toBeInTheDocument();
    expect(stage.querySelector(".px-hud-emblem-halo")).toBeInTheDocument();
    expect(stage.querySelector(".px-ground-shadow")).not.toBeInTheDocument();
  });

  it("shows pending approvals badge only when count is greater than zero", () => {
    const { rerender } = render(
      <CompanionStage state={CompanionState.Idle} activityLabel="Ready" />,
    );
    expect(screen.queryByTestId("companion-approvals-badge")).not.toBeInTheDocument();

    rerender(
      <CompanionStage
        state={CompanionState.Alert}
        activityLabel="1 pending approval"
        pendingApprovalsCount={1}
      />,
    );
    expect(screen.getByTestId("companion-approvals-badge")).toHaveTextContent("1 approval pending");

    rerender(
      <CompanionStage
        state={CompanionState.Alert}
        activityLabel="3 pending approvals"
        pendingApprovalsCount={3}
      />,
    );
    expect(screen.getByTestId("companion-approvals-badge")).toHaveTextContent("3 approvals pending");

    rerender(
      <CompanionStage
        state={CompanionState.Idle}
        activityLabel="Ready"
        pendingApprovalsCount={0}
      />,
    );
    expect(screen.queryByTestId("companion-approvals-badge")).not.toBeInTheDocument();
  });

  it("renders optional runtime label and fires Open System Map callback", () => {
    const onOpenSystemMap = vi.fn();
    const { rerender } = render(
      <CompanionStage
        state={CompanionState.Idle}
        activityLabel="Ready"
        runtimeLabel="Connected"
        runtimeReady={true}
      />,
    );
    expect(screen.getByText("Connected")).toBeInTheDocument();
    expect(screen.queryByTestId("open-system-map-btn")).not.toBeInTheDocument();

    rerender(
      <CompanionStage
        state={CompanionState.Thinking}
        activityLabel="Using Read goals"
        runtimeLabel="Setup Needed"
        runtimeReady={false}
        onOpenSystemMap={onOpenSystemMap}
      />,
    );
    expect(screen.getByText("Setup Needed")).toBeInTheDocument();
    expect(screen.getByTestId("companion-activity-pill")).toHaveTextContent("Using Read goals");

    const mapBtn = screen.getByTestId("open-system-map-btn");
    expect(mapBtn).toHaveTextContent("Open System Map");
    fireEvent.click(mapBtn);
    expect(onOpenSystemMap).toHaveBeenCalledTimes(1);
  });

  it("propagates paused state to portrait without spawning frame timers", () => {
    vi.useFakeTimers();
    const setIntervalSpy = vi.spyOn(window, "setInterval");
    try {
      const { rerender } = render(
        <CompanionStage
          state={CompanionState.Thinking}
          activityLabel="Thinking"
          paused={true}
        />,
      );
      expect(screen.getByTestId("companion-stage")).toHaveAttribute("data-paused", "true");
      expect(screen.getByRole("img", { name: /Seraph companion/i })).toHaveAttribute("data-paused", "true");
      expect(setIntervalSpy).not.toHaveBeenCalled();

      rerender(
        <CompanionStage
          state={CompanionState.Thinking}
          activityLabel="Thinking"
          paused={false}
        />,
      );
      expect(screen.getByTestId("companion-stage")).toHaveAttribute("data-paused", "false");
      expect(screen.getByRole("img", { name: /Seraph companion/i })).toHaveAttribute("data-paused", "false");
      expect(setIntervalSpy).not.toHaveBeenCalled();
    } finally {
      setIntervalSpy.mockRestore();
      vi.useRealTimers();
    }
  });

  it("never shows Ready when disconnected or runtime is not ready", () => {
    const { rerender } = render(
      <CompanionStage
        state={CompanionState.Idle}
        connected={false}
        runtimeReady={false}
        runtimeLabel="Backend Offline"
        activityLabel="Backend Offline"
      />,
    );
    const stage = screen.getByTestId("companion-stage");
    expect(stage).toHaveAttribute("data-connected", "false");
    const statusBadge = screen.getByTestId("companion-status-badge");
    expect(statusBadge).toHaveTextContent("Offline");
    expect(statusBadge).not.toHaveTextContent("Ready");
    expect(statusBadge.querySelector(".px-badge--blocked")).toBeInTheDocument();

    rerender(
      <CompanionStage
        state={CompanionState.Idle}
        connected={true}
        runtimeReady={false}
        runtimeLabel="Sign In Needed"
        activityLabel="Check setup in System"
      />,
    );
    expect(screen.getByTestId("companion-stage")).toHaveAttribute("data-connected", "true");
    expect(screen.getByTestId("companion-status-badge")).toHaveTextContent("Sign In Needed");
    expect(screen.getByTestId("companion-status-badge")).not.toHaveTextContent("Ready");
    expect(within(screen.getByTestId("companion-stage")).getAllByText("Sign In Needed")).toHaveLength(1);
  });
});
