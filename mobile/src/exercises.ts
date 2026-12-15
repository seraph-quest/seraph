import type { CoachMode } from "./types";

/**
 * Every exercise Keel offers, from both books. Shared between client and
 * server: no server-only imports here. Purposes paraphrase the books; never quote.
 */
export type ExerciseId =
  | "morning"
  | "evening"
  | "reflect"
  | "review"
  | "weekly"
  | "capture"
  | "decide"
  | "principle"
  | "diagnose"
  | "quiet_room"
  | "rehearse"
  | "acted_as"
  | "win"
  | "dry_run"
  | "self_image"
  | "pause"
  | "forgive"
  | "happiness";

/**
 * How an exercise shows up on the overview grid.
 * - rhythm: has a default rhythm (daily or N a week) the user can change.
 * - event: due when something happens (a pain to reflect on, a decision to check).
 * - free: done whenever; on the grid only in green, you can't be behind on it.
 * - none: offered on the Exercises page only, never on the grid unless given a rhythm.
 */
export type Track = "rhythm" | "event" | "free" | "none";

export type Book = "principles" | "maltz";

export interface Exercise {
  id: ExerciseId;
  book: Book;
  label: string;
  /** One line on what it is for. */
  purpose: string;
  track: Track;
  /** How a conversation for it starts. `intent` opens the composer in that mode instead of sending. */
  start: { prompt: string; mode: CoachMode } | { intent: "pain" | "decide" | "principle" };
}

export const EXERCISES: Exercise[] = [
  { id: "morning", book: "principles", label: "Morning check-in", purpose: "Two minutes to set up the day: one principle to rehearse, and where today will test you.", track: "rhythm", start: { prompt: "Morning check-in.", mode: "morning" } },
  { id: "evening", book: "principles", label: "Evening check-in", purpose: "What stung and what went well, caught the same day.", track: "rhythm", start: { prompt: "Evening check-in.", mode: "evening" } },
  { id: "reflect", book: "principles", label: "Reflect on a pain", purpose: "Once a pain has cooled, ask why until you reach the habit or setup behind it.", track: "event", start: { prompt: "Help me reflect on something that went badly.", mode: "reflect" } },
  { id: "review", book: "principles", label: "Check a decision", purpose: "Compare what you predicted with what happened, and keep the lesson.", track: "event", start: { prompt: "Let's review a decision that's due.", mode: "review" } },
  { id: "weekly", book: "principles", label: "Weekly review", purpose: "Look back at the week and find one pattern worth a rule.", track: "rhythm", start: { prompt: "Let's do my weekly review.", mode: "weekly" } },
  { id: "capture", book: "principles", label: "Log a pain", purpose: "Catch a painful moment while it's fresh, to reflect on later.", track: "none", start: { intent: "pain" } },
  { id: "decide", book: "principles", label: "Make a decision", purpose: "Options, consequences, and a prediction you can check later.", track: "none", start: { intent: "decide" } },
  { id: "principle", book: "principles", label: "Write a principle", purpose: "Turn a lesson into an if → then rule you can follow in the moment.", track: "none", start: { intent: "principle" } },
  { id: "diagnose", book: "principles", label: "Diagnose a recurring problem", purpose: "Separate what happened just before from the root cause, then design a fix.", track: "none", start: { prompt: "Help me diagnose a problem that keeps coming back.", mode: "diagnose" } },

  { id: "quiet_room", book: "maltz", label: "Quiet room", purpose: "A few minutes in a calm place of your own, to reset before the day or a hard moment.", track: "rhythm", start: { prompt: "Quiet room: help me settle for a few minutes.", mode: "quiet_room" } },
  { id: "rehearse", book: "maltz", label: "Rehearse", purpose: "Theater of the mind: picture yourself handling the moment the way you intend, before life tests it.", track: "rhythm", start: { prompt: "Let's rehearse one of my principles.", mode: "rehearse" } },
  { id: "acted_as", book: "maltz", label: "Acted as my self-image", purpose: "Each day, did you act as the person you're becoming? About three weeks makes it feel like you.", track: "rhythm", start: { prompt: "I want to log whether I acted as my self-image today.", mode: "auto" } },
  { id: "win", book: "maltz", label: "Log a win", purpose: "Keep a success memory: what went well and how it felt, to recall before a hard moment.", track: "free", start: { prompt: "Something went well today.", mode: "auto" } },
  { id: "dry_run", book: "maltz", label: "Dry run", purpose: "Before something hard: relive a past success, then walk through the coming moment calmly.", track: "free", start: { prompt: "Dry run: I have something hard coming up.", mode: "dry_run" } },
  { id: "self_image", book: "maltz", label: "Write a self-image", purpose: "Who you're becoming, as “I am someone who …”, in your own words.", track: "none", start: { prompt: "I want to write a self-image: who I'm becoming.", mode: "auto" } },
  { id: "pause", book: "maltz", label: "Delayed reaction", purpose: "Practise pausing before you react to a familiar trigger.", track: "none", start: { prompt: "Delayed reaction: I want to practise pausing before I react.", mode: "pause" } },
  { id: "forgive", book: "maltz", label: "Let an old hurt go", purpose: "Stop collecting on an old debt, so it stops steering you. Nothing to excuse, nobody to tell.", track: "none", start: { prompt: "I want to let an old hurt go.", mode: "forgive" } },
  { id: "happiness", book: "maltz", label: "One good thing on purpose", purpose: "Pick one thing today to enjoy or appreciate, on purpose.", track: "none", start: { prompt: "One good thing on purpose today.", mode: "happiness" } },
];

export const EXERCISE_IDS = EXERCISES.map((e) => e.id) as [ExerciseId, ...ExerciseId[]];

export const exercise = (id: ExerciseId): Exercise => EXERCISES.find((e) => e.id === id)!;

export const BOOK_LABEL: Record<Book, string> = {
  principles: "Principles",
  maltz: "Psycho-Cybernetics",
};

/** Evening-type exercises: done before 04:00, they count for the day before. */
export const SPILLS: ExerciseId[] = ["evening", "acted_as"];

/** Exercises the coach logs with log_exercise (the rest are logged by their own tools). */
export const LOGGABLE = ["quiet_room", "dry_run", "pause", "forgive", "happiness"] as const;
export type LoggableExercise = (typeof LOGGABLE)[number];

/** Exercises the user can mark done themselves ("I did it"): things that happen away from the app. */
export const MARKABLE: ExerciseId[] = ["quiet_room", "acted_as", "dry_run", "pause", "forgive", "happiness"];

/** A rhythm: every day, N days a week, or off. */
export type Rule = { per: "day" } | { per: "week"; times: number } | { per: "off" };

export const DEFAULT_RHYTHM: Partial<Record<ExerciseId, Rule>> = {
  morning: { per: "day" },
  evening: { per: "day" },
  quiet_room: { per: "day" },
  rehearse: { per: "week", times: 3 },
  weekly: { per: "week", times: 1 },
  acted_as: { per: "day" },
};

/** Events are due this many days after they come due, then they're overdue. */
export const GRACE_DAYS = 2;

export function ruleLabel(r: Rule | undefined): string {
  if (!r || r.per === "off") return "No rhythm";
  if (r.per === "day") return "Every day";
  return r.times === 1 ? "Once a week" : r.times === 7 ? "Every day" : `${r.times}× a week`;
}
