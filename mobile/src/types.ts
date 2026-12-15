/**
 * App-local view types. API shapes live in `contract.ts` (generated from the
 * backend); these describe only what the phone computes for its own screens.
 */
import type { CoachMode } from "./contract";

export type { CheckinKind, CoachMode, RecordKind } from "./contract";

export interface CoachMessage { role: "user" | "assistant"; text: string }
export type Cell = "done" | "due" | "missed" | "rest" | "none";
export type Book = "principles" | "maltz";
export interface OverviewRow {
  id: string;
  label: string;
  book: Book;
  summary: string;
  tone: "ok" | "due" | "behind" | "quiet";
  cells: Cell[];
}
export interface Step { exercise: string; text: string; prompt: string; mode: CoachMode; threadId?: string }
export interface Overview { days: string[]; today: string; rows: OverviewRow[]; behind: Step[]; next?: Step }
