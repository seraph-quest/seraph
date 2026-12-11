export type CheckinKind = "morning" | "evening";
export type CoachMode = "auto" | "capture" | "reflect" | "diagnose" | "decide" | "principle" | "review" | "weekly" |
  "rehearse" | "morning" | "evening" | "guide" | "quiet_room" | "dry_run" | "pause" | "forgive" |
  "happiness";
export type RecordKind = "pain" | "issue" | "principle" | "decision" | "self_image" | "win";
export interface RecordItem {
  id: string;
  type: RecordKind;
  title: string;
  status: string;
  data: string;
  confirmed: 0 | 1;
  due_at: number | null;
  created_at: number;
  thread_id: string | null;
}
export interface RecordView { record: RecordItem; revision: number }
export interface ThreadSummary { id: string; title: string; updated_at: number }
export interface ThreadDetail extends ThreadSummary { messages: string }
export interface CoachMessage { role: "user" | "assistant"; text: string }
export interface CoachProposal {
  proposal_id: string;
  confirmation_digest: string;
  record: { title: string; type: RecordKind; status: string; data: Record<string, unknown> };
}
export interface CoachReply {
  thread_id: string;
  message_id: string;
  reply: string;
  revision: number;
  proposal: CoachProposal | null;
}
export interface Activity { exercise: string; day: string }
export interface Rhythm {
  rules: Record<string, { per: "day" | "week" | "off"; times: number | null }>;
  rest_days: number[];
  started: string | null;
  since: Record<string, string>;
}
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
