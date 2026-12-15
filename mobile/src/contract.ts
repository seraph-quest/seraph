/**
 * The phone's view of the Seraph Coach API contract (#1478, #1519).
 *
 * Every shape here comes from the cockpit's generated client
 * (`frontend/src/lib/coachApi.generated.ts`, produced by
 * `npm run generate:coach-contracts` from the backend OpenAPI export). The
 * imports are type-only, so nothing from outside `mobile/` is bundled; the
 * phone and the cockpit read the same generated file, and a backend contract
 * change fails `npm run typecheck` here. Nothing in this module defines or
 * copies a response shape.
 */
import type { components, paths } from "../../frontend/src/lib/coachApi.generated";
import type { CoachTurnRequest } from "../../frontend/src/lib/coachContracts";

export type { paths };
type Schemas = components["schemas"];

export type CheckinKind = Schemas["CheckinKind"];
export type CheckinAnswer = Schemas["CheckinAnswer"];
export type CoachMode = Schemas["CoachMode"];
export type CoachProposal = Schemas["CoachProposal"];
export type CoachTurnResult = Schemas["CoachTurnResult"];
export type CoachThreadRead = Schemas["CoachThreadRead"];
export type ConversationStatus = Schemas["CoachConversationStatus"];
export type MorningFocus = Schemas["CoachMorningFocus"];
export type Activity = Schemas["KeelActivity"];
export type RecordItem = Schemas["KeelRecord"];
export type RecordKind = Schemas["RecordInput"]["type"];
export type RecordView = Schemas["RecordView"];
export type Rhythm = Schemas["RhythmState"];
export type ThreadSummary = Schemas["ThreadSummary"];
export type KeepBody = Schemas["RestoreTrashBody"];

/**
 * CONTRACT GAP (#1519): the turn request has no declared body in the OpenAPI
 * export yet. The phone uses the cockpit's single named stand-in rather than a
 * copy of its own; both move to the generated body when it lands.
 */
export type TurnRequest = CoachTurnRequest;

export type ApiPath = keyof paths;
export type Method = "get" | "post" | "put";

/** The JSON body of a route's 200 response, read from the generated contract. */
export type Ok<P extends ApiPath, M extends Method> =
  paths[P][M] extends { responses: { 200: { content: { "application/json": infer R } } } } ? R : never;

/** A route's query parameters, read from the generated contract. */
export type Query<P extends ApiPath, M extends Method> =
  paths[P][M] extends { parameters: { query?: infer Q } } ? NonNullable<Q> : never;
