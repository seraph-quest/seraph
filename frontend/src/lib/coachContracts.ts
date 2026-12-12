/**
 * Thin typed re-exports of the generated Coach API contract (#1519).
 *
 * The generated client (`coachApi.generated.ts`, produced by
 * `npm run generate:coach-contracts` from the backend OpenAPI export) is the
 * only shape set. Every export here is an indexed access into its schemas, so
 * cockpit components can read contract shapes under coach-domain names
 * without repeating `components["schemas"][...]` at every use site. Nothing
 * in this module defines or copies a shape.
 */
import type { components } from "./coachApi.generated";

/** Journal record kinds a record input accepts (the contract's record kinds minus "goal"). */
export type CoachKind = components["schemas"]["RecordInput"]["type"];
export type CoachRecord = components["schemas"]["KeelRecord"];
export type CoachRecordView = components["schemas"]["RecordView"];
export type CoachThreadSummary = components["schemas"]["ThreadSummary"];
/** The journal thread body the read endpoint returns. */
export type CoachThread = components["schemas"]["KeelThread"];
/**
 * A thread as the cockpit holds it. The revision the composer needs is
 * delivered through the X-Coach-Thread-Revision response header
 * (read_thread in backend/src/api/coach.py), which the OpenAPI export does
 * not model, so the client enriches the read with it.
 */
export type CoachThreadView = components["schemas"]["CoachThreadRead"] & { revision?: number };
export type CoachTrashItem = components["schemas"]["TrashItem"];
export type CoachTrashSnapshot = components["schemas"]["TrashSnapshot"];
export type CoachActivity = components["schemas"]["KeelActivity"];
export type CoachRhythm = components["schemas"]["RhythmState"];
export type CoachConversationStatus = components["schemas"]["CoachConversationStatus"];
export type CoachProposal = components["schemas"]["CoachProposal"];
export type CoachTurnResult = components["schemas"]["CoachTurnResult"];

/**
 * CONTRACT GAP (#1519): the conversation-turns route parses its raw JSON body
 * (start_conversation_turn in backend/src/api/coach.py), so the turn request
 * carries no declared request body in the OpenAPI export and has no generated
 * schema. This is the one request shape the frontend still names locally;
 * extending the contract is tracked separately rather than copied here.
 */
export type CoachTurnRequest = {
  thread_id: string;
  message_id: string;
  expected_revision: number;
  text: string;
  about_record_id?: string;
  about_record_revision?: number;
};