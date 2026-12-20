/**
 * Thin typed re-exports of the generated Coach API contract (#1519).
 *
 * The generated client (`coachApi.generated.ts`, produced by
 * `npm run generate:coach-contracts` from the backend OpenAPI export) is the
 * only shape set. Every export here is an indexed access into its schemas or
 * operations (or a type derived from one), so cockpit components can read
 * contract shapes under coach-domain names without repeating
 * `components["schemas"][...]` at every use site. Nothing in this module
 * defines or copies a shape.
 */
import type { components, paths } from "./coachApi.generated";

/** Journal record kinds a record input accepts (the contract's record kinds minus "goal"). */
export type CoachKind = components["schemas"]["RecordInput"]["type"];
export type CoachRecord = components["schemas"]["KeelRecord"];
export type CoachRecordView = components["schemas"]["RecordView"];
export type CoachThreadSummary = components["schemas"]["ThreadSummary"];
/** The journal thread body the read endpoint returns. */
export type CoachThread = components["schemas"]["KeelThread"];
/**
 * A thread as the cockpit holds it: the read body plus the revision the
 * composer needs, which read_thread (backend/src/api/coach.py) declares as the
 * X-Coach-Thread-Revision response header. The client parses the header into
 * this field; its type is the contract's.
 */
export type CoachThreadView = components["schemas"]["CoachThreadRead"] & {
  revision?: paths["/api/coach/journal/threads/{thread_id}"]["get"]["responses"][200]["headers"]["X-Coach-Thread-Revision"];
};
export type CoachTrashItem = components["schemas"]["TrashItem"];
export type CoachTrashSnapshot = components["schemas"]["TrashSnapshot"];
export type CoachActivity = components["schemas"]["KeelActivity"];
export type CoachRhythm = components["schemas"]["RhythmState"];
export type CoachConversationStatus = components["schemas"]["CoachConversationStatus"];
export type CoachProposal = components["schemas"]["CoachProposal"];
export type CoachTurnResult = components["schemas"]["CoachTurnResult"];

export type CoachEvidencePreferences = components["schemas"]["EvidencePreferences"];
/** A work-evidence source the operator can switch on or off. */
export type CoachEvidenceSource = keyof CoachEvidencePreferences;

/*
 * Request bodies. Every /api/coach route that takes a body declares it in the
 * backend contract (#1519), so each request shape is the generated one.
 */
export type CoachRecordInput = components["schemas"]["RecordInput"];
export type CoachRecordUpdate = components["schemas"]["RecordUpdate"];
/**
 * openapi-typescript marks a field with a non-null default as present, which
 * is right for responses; a request may leave the defaulted `limit` out and
 * the backend applies its default.
 */
export type CoachSearchRequest = Omit<components["schemas"]["SearchJournalBody"], "limit">
  & Partial<Pick<components["schemas"]["SearchJournalBody"], "limit">>;
export type CoachKeepRequest = components["schemas"]["RestoreTrashBody"];
export type CoachRestoreRequest = components["schemas"]["RestoreLinkedTrashBody"];
export type CoachDeleteRequest = components["schemas"]["DeleteTrashBody"];
export type CoachEmptyTrashRequest = components["schemas"]["EmptyTrashBody"];
export type CoachOutcomeRequest = components["schemas"]["PrincipleOutcomeInput"];
export type CoachExerciseDoneRequest = components["schemas"]["ManualExerciseInput"];
export type CoachTurnRequest = components["schemas"]["CoachTurnInput"];
export type CoachConfirmationRequest = components["schemas"]["CoachConfirmation"];
export type CoachEvidenceSourceRequest = components["schemas"]["EvidenceSourceBody"];

/* Responses the generated client types only through the operation itself. */
type JsonResponse<P extends keyof paths, M extends keyof paths[P]> =
  paths[P][M] extends { responses: { 200: { content: { "application/json": infer Body } } } } ? Body : never;
export type CoachDeleteResult = JsonResponse<"/api/coach/journal/trash/{collection}/{item_key}/delete", "post">;
export type CoachEmptyTrashResult = JsonResponse<"/api/coach/journal/trash/empty", "post">;
