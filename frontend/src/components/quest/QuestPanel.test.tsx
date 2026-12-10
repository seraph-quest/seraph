import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { QuestPanel } from "./QuestPanel";
import { useChatStore } from "../../stores/chatStore";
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

describe("QuestPanel filters", () => {
  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({}))));
    useChatStore.setState({ questPanelOpen: true });
    useQuestStore.setState({ goalTree: tree, dashboard: null, loading: false, refresh: vi.fn().mockResolvedValue(undefined) });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    useChatStore.setState({ questPanelOpen: false });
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

  it("opens the priority editor from the list's New goal button", () => {
    render(<QuestPanel />);
    fireEvent.click(screen.getByRole("button", { name: "New goal" }));
    expect(screen.getByText("New Priority")).toBeInTheDocument();
  });
});
