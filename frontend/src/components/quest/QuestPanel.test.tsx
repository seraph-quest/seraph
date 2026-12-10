import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { QuestPanel, useGoalsInlineHost } from "./QuestPanel";
import { useChatStore } from "../../stores/chatStore";
import { useCockpitLayoutStore } from "../../stores/cockpitLayoutStore";
import { useQuestStore } from "../../stores/questStore";
import type { GoalInfo } from "../../types";

function goal(overrides: Partial<GoalInfo>): GoalInfo {
  return {
    id: "g",
    parent_id: null,
    path: "/",
    level: "weekly",
    title: "Goal",
    description: null,
    status: "active",
    domain: "productivity",
    start_date: null,
    due_date: null,
    sort_order: 0,
    ...overrides,
  };
}

const tree = [
  goal({ id: "g1", title: "Ship the release", level: "weekly", domain: "productivity" }),
  goal({ id: "g2", title: "Run three times", level: "daily", domain: "health" }),
  goal({ id: "g3", title: "Ship a talk", level: "quarterly", domain: "influence" }),
];

const titles = () => ["Ship the release", "Run three times", "Ship a talk"].filter((title) => screen.queryByText(title));

describe("QuestPanel", () => {
  let questSnapshot: ReturnType<typeof useQuestStore.getState>;
  let chatSnapshot: ReturnType<typeof useChatStore.getState>;
  let layoutSnapshot: ReturnType<typeof useCockpitLayoutStore.getState>;
  let hostSnapshot: ReturnType<typeof useGoalsInlineHost.getState>;

  beforeEach(() => {
    questSnapshot = useQuestStore.getState();
    chatSnapshot = useChatStore.getState();
    layoutSnapshot = useCockpitLayoutStore.getState();
    hostSnapshot = useGoalsInlineHost.getState();
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({}))));
    useChatStore.setState({ questPanelOpen: true });
    useQuestStore.setState({ goalTree: tree, dashboard: null, loading: false, refresh: vi.fn().mockResolvedValue(undefined) });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    useQuestStore.setState(questSnapshot, true);
    useChatStore.setState(chatSnapshot, true);
    useCockpitLayoutStore.setState(layoutSnapshot, true);
    useGoalsInlineHost.setState(hostSnapshot, true);
  });

  it("filters the tree from the labelled search, level and domain fields", () => {
    render(<QuestPanel />);
    expect(titles()).toEqual(["Ship the release", "Run three times", "Ship a talk"]);

    fireEvent.change(screen.getByLabelText("Search priorities"), { target: { value: "ship" } });
    expect(titles()).toEqual(["Ship the release", "Ship a talk"]);

    fireEvent.change(screen.getByLabelText("Level"), { target: { value: "quarterly" } });
    expect(titles()).toEqual(["Ship a talk"]);

    fireEvent.change(screen.getByLabelText("Search priorities"), { target: { value: "" } });
    fireEvent.change(screen.getByLabelText("Level"), { target: { value: "" } });
    fireEvent.change(screen.getByLabelText("Domain"), { target: { value: "health" } });
    expect(titles()).toEqual(["Run three times"]);

    fireEvent.change(screen.getByLabelText("Domain"), { target: { value: "growth" } });
    expect(titles()).toEqual([]);
    expect(screen.getByText("No priorities match the current filters.")).toBeInTheDocument();
  });

  it("opens the priority editor from the list's New goal button in the modal", () => {
    render(<QuestPanel />);
    // Modal mode: the list's button is the only New goal (inline, the section header has its own).
    expect(screen.getAllByRole("button", { name: "New goal" })).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "New goal" }));
    expect(screen.getByText("New Priority")).toBeInTheDocument();
  });

  it("shows one New goal inline, the section header's, and it opens the editor", () => {
    const host = document.createElement("div");
    document.body.appendChild(host);
    useChatStore.setState({ questPanelOpen: false });
    useCockpitLayoutStore.setState({ activeSection: "goals" });
    useGoalsInlineHost.setState({ host });
    render(<QuestPanel />);

    expect(screen.getByTestId("cockpit-goals-section")).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "New goal" })).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "New goal" }));
    expect(screen.getByText("New Priority")).toBeInTheDocument();
    host.remove();
  });
});
