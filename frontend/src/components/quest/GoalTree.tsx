import { useState } from "react";
import { GoalUpdateError, useQuestStore } from "../../stores/questStore";
import type { GoalInfo } from "../../types";
import { Button, Checkbox } from "../ui";

/** Statuses the checkbox alone cannot say (it only knows done or not done). */
const STATUS_WORDS: Record<string, string> = {
  paused: "Paused",
  abandoned: "Abandoned",
};

const LEVEL_COLORS: Record<string, string> = {
  vision: "text-retro-highlight",
  annual: "text-retro-border",
  quarterly: "text-retro-text",
  monthly: "text-retro-text/80",
  weekly: "text-retro-text/70",
  daily: "text-retro-text/60",
};

interface Props {
  goals: GoalInfo[];
  depth: number;
  onEdit?: (goal: GoalInfo) => void;
  onInspect?: (goal: GoalInfo) => void;
}

export function GoalTree({ goals, depth, onEdit, onInspect }: Props) {
  const updateGoal = useQuestStore((s) => s.updateGoal);
  const deleteGoal = useQuestStore((s) => s.deleteGoal);
  const [error, setError] = useState<string | null>(null);

  const toggleGoal = (goal: GoalInfo, isCompleted: boolean) => {
    setError(null);
    void updateGoal(goal.id, {
      status: isCompleted ? "active" : "completed",
      ...(typeof goal.revision === "number" ? { expected_revision: goal.revision } : {}),
    }).catch((err: unknown) => {
      if (err instanceof GoalUpdateError && err.code === "stale_goal_revision") {
        setError("This priority changed elsewhere. Refresh before changing its status.");
      } else if (err instanceof GoalUpdateError) {
        setError(err.message);
      } else {
        setError("Priority status could not be updated.");
      }
    });
  };

  return (
    <div className={depth > 0 ? "ml-3 border-l border-retro-border/15 pl-2" : ""}>
      {goals.map((goal) => {
        const color = LEVEL_COLORS[goal.level] ?? "text-retro-text/60";
        const isCompleted = goal.status === "completed";
        const recoveredReadOnly = goal.ownership_access === "recovered_read_only";
        const statusWord = goal.status === "active" || isCompleted ? null : STATUS_WORDS[goal.status] ?? goal.status;
        const statusWordId = `goal-status-word-${goal.id}`;

        return (
          <div key={goal.id} className="mb-1">
            <div className="flex flex-wrap items-start gap-x-2 gap-y-1 group" data-testid={`goal-row-${goal.id}`}>
              <Checkbox
                className="mt-1"
                checked={isCompleted}
                disabled={recoveredReadOnly}
                aria-label={`Done: ${goal.title}`}
                aria-describedby={statusWord ? statusWordId : undefined}
                onChange={() => toggleGoal(goal, isCompleted)}
              />
              <div className="flex-1 min-w-[10rem]">
                <span
                  className={`text-sm ${color} ${
                    isCompleted ? "line-through opacity-50" : ""
                  }`}
                >
                  {goal.title}
                </span>
                {statusWord && (
                  <span id={statusWordId} className="text-xs text-retro-text/50 ml-1" data-testid={`goal-status-${goal.id}`}>
                    {statusWord}
                  </span>
                )}
                {recoveredReadOnly && <span className="block text-xs text-amber-300">Recovered original · read only. Create fresh intent from ownership recovery.</span>}
                {goal.due_date && (
                  <span className="text-xs text-retro-text/30 ml-1">
                    {new Date(goal.due_date).toLocaleDateString("en-US", {
                      month: "short",
                      day: "numeric",
                    })}
                  </span>
                )}
                {goal.success_criterion && (
                  <span
                    className="block text-xs text-retro-text/40 truncate"
                    title={`Success criterion: ${goal.success_criterion.description}`}
                    data-testid={`goal-criterion-${goal.id}`}
                  >
                    ✓ {goal.success_criterion.description}
                    {goal.success_criterion.evidence_refs.length > 0
                      ? ` · ${goal.success_criterion.evidence_refs.length} evidence ref${goal.success_criterion.evidence_refs.length === 1 ? "" : "s"}`
                      : " · evidence pending"}
                  </span>
                )}
                {error && (
                  <div className="text-xs text-rose-400" role="status" aria-live="polite">
                    {error}
                  </div>
                )}
                <span className="text-xs text-retro-text/20 ml-1 hidden group-hover:inline group-focus-within:inline" data-testid={`goal-level-${goal.id}`}>
                  {goal.level}
                </span>
              </div>
              {/* Narrow rows (390px, nested levels) drop the actions under the title instead of crushing it.
                  Below sm (phones, touch) they are always shown; from sm up they appear on hover or focus. */}
              <div data-testid={`goal-actions-${goal.id}`} className="flex flex-wrap items-center gap-1 basis-full pl-6 sm:basis-auto sm:pl-0 opacity-100 sm:opacity-0 sm:group-hover:opacity-100 sm:group-focus-within:opacity-100">
                {onInspect && !recoveredReadOnly && (
                  <Button
                    variant="quiet"
                    size="compact"
                    onClick={() => onInspect(goal)}
                    aria-label={`Inspect ${goal.title}`}
                  >
                    Inspect
                  </Button>
                )}
                {onEdit && !recoveredReadOnly && (
                  <Button
                    variant="quiet"
                    size="compact"
                    onClick={() => onEdit(goal)}
                    aria-label={`Edit ${goal.title}`}
                  >
                    Edit
                  </Button>
                )}
                <Button
                  variant="danger"
                  size="compact"
                  disabled={recoveredReadOnly}
                  onClick={() => {
                    if (window.confirm(`Delete "${goal.title}"?`)) {
                      deleteGoal(goal.id);
                    }
                  }}
                  aria-label={`Delete ${goal.title}`}
                >
                  Delete
                </Button>
              </div>
            </div>
            {goal.children && goal.children.length > 0 && (
              <GoalTree goals={goal.children} depth={depth + 1} onEdit={onEdit} onInspect={onInspect} />
            )}
          </div>
        );
      })}
    </div>
  );
}
