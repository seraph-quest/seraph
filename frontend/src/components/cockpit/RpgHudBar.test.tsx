import { fireEvent, render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { describe, expect, it, vi } from "vitest";

import {
  RpgHudBar,
  computeQuestHudProgress,
  seraphPortraitSrc,
  type RpgHudDashboard,
} from "./RpgHudBar";
import type { SeraphPresenceState } from "./seraphPresence";

describe("RpgHudBar", () => {
  it.each<[SeraphPresenceState, string, string]>([
    ["idle", "/pixel/seraph-idle.png", "READY"],
    ["thinking", "/pixel/seraph-active.png", "CASTING"],
    ["tool_use", "/pixel/seraph-active.png", "CASTING"],
    ["responding", "/pixel/seraph-active.png", "CASTING"],
    ["approval_wait", "/pixel/seraph-alert.png", "ALERT"],
    ["error", "/pixel/seraph-alert.png", "ALERT"],
    ["proactive", "/pixel/seraph-alert.png", "ALERT"],
    ["offline", "/pixel/seraph-alert.png", "OFFLINE"],
  ])(
    "switches portrait and badge for presence state %s",
    (presenceState, expectedSrc, expectedBadge) => {
      expect(seraphPortraitSrc(presenceState)).toBe(expectedSrc);

      render(
        <RpgHudBar
          presenceState={presenceState}
          activityLabel={`State: ${presenceState}`}
          activityDetail={`Detail for ${presenceState}`}
          routeLabel="Local Gemma · GPU"
          dashboard={null}
        />,
      );

      const portrait = screen.getByTestId("rpg-hud-portrait");
      expect(portrait).toHaveAttribute("src", expectedSrc);
      expect(portrait).toHaveAttribute("alt", `Seraph guardian portrait (${presenceState})`);
      expect(screen.getByTestId("rpg-hud-bar")).toHaveTextContent(expectedBadge);
      expect(screen.getByTestId("rpg-hud-route")).toHaveTextContent("Local Gemma · GPU");
      expect(screen.getByRole("button", { name: `Guardian status: State: ${presenceState}` })).toHaveAttribute(
        "title",
        `Detail for ${presenceState}`,
      );
    },
  );

  it("computes quest level and XP progress accurately", () => {
    expect(computeQuestHudProgress({ active_count: 2, completed_count: 0 })).toEqual({
      level: 1,
      completed: 0,
      active: 2,
      xpInLevel: 0,
      xpNeeded: 3,
      xpPct: 0,
    });

    expect(computeQuestHudProgress({ active_count: 4, completed_count: 7 })).toEqual({
      level: 3,
      completed: 7,
      active: 4,
      xpInLevel: 1,
      xpNeeded: 3,
      xpPct: 33,
    });

    expect(computeQuestHudProgress(null, 5)).toEqual({
      level: 1,
      completed: 0,
      active: 5,
      xpInLevel: 0,
      xpNeeded: 3,
      xpPct: 0,
    });
  });

  it("renders fallback activeCount when dashboard is null", () => {
    render(
      <RpgHudBar
        presenceState="idle"
        activityLabel="Idle"
        activityDetail="Ready"
        routeLabel="Local Gemma"
        dashboard={null}
        fallbackActiveCount={4}
      />,
    );

    const xpButton = screen.getByTestId("rpg-hud-xp");
    expect(xpButton).toHaveTextContent("LVL 1");
    expect(xpButton).toHaveTextContent("0 cleared · 4 active quests");
    expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "0");
    expect(xpButton.querySelector(".rpg-xp-fill")).toHaveStyle({ width: "0%" });
    expect(xpButton.querySelectorAll(".rpg-domain-pip")).toHaveLength(0);
  });

  it("renders quest XP and up to 5 domain pips when dashboard domains are present", () => {
    const dashboard: RpgHudDashboard = {
      active_count: 6,
      completed_count: 7,
      total_count: 13,
      domains: {
        productivity: { active: 2, completed: 3, total: 5, progress: 60 },
        performance: { active: 1, completed: 1, total: 2, progress: 50 },
        health: { active: 1, completed: 2, total: 3, progress: 67 },
        influence: { active: 1, completed: 0, total: 1, progress: 0 },
        growth: { active: 1, completed: 1, total: 2, progress: 50 },
        custom_ignored: { active: 1, completed: 0, total: 1, progress: 0 },
      },
    };

    render(
      <RpgHudBar
        presenceState="thinking"
        activityLabel="Thinking"
        activityDetail="Reasoning"
        routeLabel="Local Gemma"
        dashboard={dashboard}
      />,
    );

    const xpButton = screen.getByTestId("rpg-hud-xp");
    expect(xpButton).toHaveTextContent("LVL 3");
    expect(xpButton).toHaveTextContent("7 cleared · 6 active quests");
    expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "1");
    expect(xpButton.querySelector(".rpg-xp-fill")).toHaveStyle({ width: "33%" });

    const pips = xpButton.querySelectorAll(".rpg-domain-pip");
    expect(pips).toHaveLength(5);
    expect(screen.getByTestId("rpg-domain-pip-productivity")).toHaveTextContent("PRD3/5");
    expect(screen.getByTestId("rpg-domain-pip-performance")).toHaveTextContent("PRF1/2");
    expect(screen.getByTestId("rpg-domain-pip-health")).toHaveTextContent("HLT2/3");
    expect(screen.getByTestId("rpg-domain-pip-influence")).toHaveTextContent("INF0/1");
    expect(screen.getByTestId("rpg-domain-pip-growth")).toHaveTextContent("GRW1/2");
  });

  it("toggles approvals pill visibility and pluralization and fires action callbacks", () => {
    const onOpenStatus = vi.fn();
    const onOpenGoals = vi.fn();
    const onOpenApprovals = vi.fn();

    const { rerender } = render(
      <RpgHudBar
        presenceState="idle"
        activityLabel="Idle"
        activityDetail="Ready"
        routeLabel="Local Gemma"
        dashboard={null}
        pendingApprovalsCount={0}
        onOpenStatus={onOpenStatus}
        onOpenGoals={onOpenGoals}
        onOpenApprovals={onOpenApprovals}
      />,
    );

    expect(screen.queryByTestId("rpg-hud-approvals")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Guardian status: Idle" }));
    expect(onOpenStatus).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByTestId("rpg-hud-xp"));
    expect(onOpenGoals).toHaveBeenCalledTimes(1);

    rerender(
      <RpgHudBar
        presenceState="approval_wait"
        activityLabel="Approval wait"
        activityDetail="Waiting for approval"
        routeLabel="Local Gemma"
        dashboard={null}
        pendingApprovalsCount={1}
        onOpenStatus={onOpenStatus}
        onOpenGoals={onOpenGoals}
        onOpenApprovals={onOpenApprovals}
      />,
    );

    const singleBtn = screen.getByTestId("rpg-hud-approvals");
    expect(singleBtn).toHaveTextContent("1 pending approval");
    expect(singleBtn).not.toHaveTextContent("approvals");

    rerender(
      <RpgHudBar
        presenceState="approval_wait"
        activityLabel="Approval wait"
        activityDetail="Waiting for approval"
        routeLabel="Local Gemma"
        dashboard={null}
        pendingApprovalsCount={3}
        onOpenStatus={onOpenStatus}
        onOpenGoals={onOpenGoals}
        onOpenApprovals={onOpenApprovals}
      />,
    );

    const multiBtn = screen.getByTestId("rpg-hud-approvals");
    expect(multiBtn).toHaveTextContent("3 pending approvals");
    fireEvent.click(multiBtn);
    expect(onOpenApprovals).toHaveBeenCalledTimes(1);

    rerender(
      <RpgHudBar
        presenceState="approval_wait"
        activityLabel="Approval wait"
        activityDetail="Waiting for approval"
        routeLabel="Local Gemma"
        dashboard={null}
        pendingApprovalsCount={8}
        onOpenStatus={onOpenStatus}
        onOpenGoals={onOpenGoals}
        onOpenApprovals={onOpenApprovals}
      />,
    );
    expect(screen.getByTestId("rpg-hud-approvals")).toHaveTextContent("8+ pending approvals");
  });
});
