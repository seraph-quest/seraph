import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { GoalTree } from "./GoalTree";
import { GoalUpdateError, useQuestStore } from "../../stores/questStore";
import type { GoalInfo } from "../../types";

function makeGoal(overrides: Partial<GoalInfo> = {}): GoalInfo {
  return {
    id: "g1",
    parent_id: null,
    path: "/",
    level: "weekly",
    title: "Ship guardian slice",
    description: null,
    status: "active",
    domain: "productivity",
    start_date: null,
    due_date: null,
    sort_order: 0,
    revision: 4,
    ...overrides,
  };
}

describe("GoalTree", () => {
  beforeEach(() => {
    useQuestStore.setState({
      updateGoal: vi.fn().mockResolvedValue(undefined),
      deleteGoal: vi.fn().mockResolvedValue(undefined),
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("shows recovered original goals while disabling historical mutation controls", () => {
    const edit = vi.fn();
    render(<GoalTree depth={0} onEdit={edit} goals={[{
      id: "old-goal", parent_id: null, path: "/", title: "Original recovered priority", description: null,
      level: "daily", domain: "productivity", status: "active", start_date: null, due_date: null, sort_order: 0,
      ownership_access: "recovered_read_only",
    }]} />);
    expect(screen.getByText(/Recovered original/)).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Done: Original recovered priority" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Delete Original recovered priority" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: /^Edit / })).not.toBeInTheDocument();
    expect(edit).not.toHaveBeenCalled();
  });

  it("shows the bounded success criterion and evidence count", () => {
    render(
      <GoalTree
        depth={0}
        goals={[{
          id: "g1",
          parent_id: null,
          path: "/",
          level: "weekly",
          title: "Ship guardian slice",
          description: null,
          status: "active",
          domain: "productivity",
          start_date: null,
          due_date: null,
          sort_order: 0,
          revision: 3,
          success_criterion: {
            criterion_id: "artifact",
            description: "A verified artifact exists",
            verifier_kind: "artifact_readback",
            target: "workspace/receipt.json",
            evidence_refs: ["artifact:receipt"],
          },
        }]}
      />,
    );

    const criterion = screen.getByTestId("goal-criterion-g1");
    expect(criterion).toHaveTextContent("A verified artifact exists");
    expect(criterion).toHaveTextContent("1 evidence ref");
  });

  it("shows a stale revision error instead of leaving a rejected status update unhandled", async () => {
    const updateGoal = vi.fn().mockRejectedValue(
      new GoalUpdateError("g1", "Refresh the goal.", { code: "stale_goal_revision", currentRevision: 2 }),
    );
    useQuestStore.setState({ updateGoal });
    render(
      <GoalTree
        depth={0}
        goals={[{
          id: "g1",
          parent_id: null,
          path: "/",
          level: "weekly",
          title: "Ship guardian slice",
          description: null,
          status: "active",
          domain: "productivity",
          start_date: null,
          due_date: null,
          sort_order: 0,
          revision: 1,
        }]}
      />,
    );

    fireEvent.click(screen.getByRole("checkbox", { name: "Done: Ship guardian slice" }));
    expect(await screen.findByRole("status")).toHaveTextContent("changed elsewhere");
    expect(updateGoal).toHaveBeenCalledWith("g1", { status: "completed", expected_revision: 1 });
  });

  it("draws status as a real checkbox named by the goal and checked only when done", () => {
    render(<GoalTree depth={0} goals={[makeGoal(), makeGoal({ id: "g2", title: "Write the notes", status: "completed" })]} />);
    const open = screen.getByRole("checkbox", { name: "Done: Ship guardian slice" });
    const done = screen.getByRole("checkbox", { name: "Done: Write the notes" });
    expect(open).toHaveAttribute("type", "checkbox");
    expect(open).not.toBeChecked();
    expect(done).toBeChecked();
    expect(open).toBeEnabled();
    expect(open).not.toHaveAttribute("aria-describedby");
    expect(screen.queryByText("[ ]")).not.toBeInTheDocument();
    expect(screen.queryByText("[x]")).not.toBeInTheDocument();
  });

  it("sends the same status update from the checkbox in both directions", () => {
    const updateGoal = vi.fn().mockResolvedValue(undefined);
    useQuestStore.setState({ updateGoal });
    render(<GoalTree depth={0} goals={[makeGoal(), makeGoal({ id: "g2", title: "Write the notes", status: "completed", revision: undefined })]} />);

    fireEvent.click(screen.getByRole("checkbox", { name: "Done: Ship guardian slice" }));
    expect(updateGoal).toHaveBeenCalledWith("g1", { status: "completed", expected_revision: 4 });

    fireEvent.click(screen.getByRole("checkbox", { name: "Done: Write the notes" }));
    expect(updateGoal).toHaveBeenCalledWith("g2", { status: "active" });
    expect(updateGoal).toHaveBeenCalledTimes(2);
  });

  it("says paused and abandoned in words beside an unchecked box, and completes them as before", () => {
    const updateGoal = vi.fn().mockResolvedValue(undefined);
    useQuestStore.setState({ updateGoal });
    render(<GoalTree depth={0} goals={[makeGoal({ status: "paused" }), makeGoal({ id: "g2", title: "Old idea", status: "abandoned", revision: undefined })]} />);
    expect(screen.getByTestId("goal-status-g1")).toHaveTextContent("Paused");
    expect(screen.getByTestId("goal-status-g2")).toHaveTextContent("Abandoned");
    expect(screen.getByRole("checkbox", { name: "Done: Ship guardian slice" })).not.toBeChecked();
    // The word is the checkbox's description, so a screen reader hears "Paused" with the box.
    expect(screen.getByRole("checkbox", { name: "Done: Ship guardian slice" })).toHaveAccessibleDescription("Paused");
    expect(screen.getByRole("checkbox", { name: "Done: Old idea" })).toHaveAccessibleDescription("Abandoned");

    fireEvent.click(screen.getByRole("checkbox", { name: "Done: Ship guardian slice" }));
    expect(updateGoal).toHaveBeenCalledWith("g1", { status: "completed", expected_revision: 4 });
  });

  it("wraps narrow rows, shows actions on phones and reveals them on hover or focus from sm up", () => {
    render(<GoalTree depth={0} goals={[makeGoal()]} onInspect={vi.fn()} onEdit={vi.fn()} />);
    expect(screen.getByTestId("goal-row-g1")).toHaveClass("flex", "flex-wrap");
    // Below sm the actions take their own line under the title and stay visible (touch has no hover).
    expect(screen.getByTestId("goal-actions-g1")).toHaveClass(
      "basis-full", "sm:basis-auto", "opacity-100", "sm:opacity-0", "sm:group-hover:opacity-100", "sm:group-focus-within:opacity-100",
    );
    expect(screen.getByTestId("goal-actions-g1")).not.toHaveClass("opacity-0");
    expect(screen.getByTestId("goal-level-g1")).toHaveClass("hidden", "group-hover:inline", "group-focus-within:inline");
    expect(screen.getByTestId("goal-level-g1")).toHaveTextContent("weekly");
  });

  it("labels the row actions with words and the goal title, and keeps their handlers", () => {
    const onInspect = vi.fn();
    const onEdit = vi.fn();
    const goal = makeGoal();
    render(<GoalTree depth={0} goals={[goal]} onInspect={onInspect} onEdit={onEdit} />);

    const inspect = screen.getByRole("button", { name: "Inspect Ship guardian slice" });
    const edit = screen.getByRole("button", { name: "Edit Ship guardian slice" });
    const remove = screen.getByRole("button", { name: "Delete Ship guardian slice" });
    expect(inspect).toHaveTextContent(/^Inspect$/);
    expect(edit).toHaveTextContent(/^Edit$/);
    expect(remove).toHaveTextContent(/^Delete$/);
    for (const button of [inspect, edit, remove]) expect(button).toHaveClass("ui-button");
    expect(screen.queryByRole("button", { name: "?" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "x" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "/" })).not.toBeInTheDocument();

    fireEvent.click(inspect);
    expect(onInspect).toHaveBeenCalledWith(goal);
    fireEvent.click(edit);
    expect(onEdit).toHaveBeenCalledWith(goal);
  });

  it("still asks before deleting, and deletes only when confirmed", () => {
    const deleteGoal = vi.fn().mockResolvedValue(undefined);
    useQuestStore.setState({ deleteGoal });
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    render(<GoalTree depth={0} goals={[makeGoal()]} />);
    const remove = screen.getByRole("button", { name: "Delete Ship guardian slice" });

    fireEvent.click(remove);
    expect(confirm).toHaveBeenLastCalledWith('Delete "Ship guardian slice"?');
    expect(deleteGoal).not.toHaveBeenCalled();

    fireEvent.click(remove);
    expect(deleteGoal).toHaveBeenCalledWith("g1");
    expect(confirm).toHaveBeenCalledTimes(2);
  });
});
