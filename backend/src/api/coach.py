"""Authenticated HTTP projection of the selected Cordis Coach journal."""

from collections.abc import Awaitable, Callable, Coroutine
from contextlib import aclosing, contextmanager
from datetime import date
from typing import Annotated, Any, Generic, Literal, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response, params
from fastapi.routing import APIRoute
from fastapi.utils import create_model_field

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.auth.service import AuthFailure, AuthenticatedOperator
from src.coach.checkins import CheckinKind
from src.coach.conversation import CoachConversationStatus
from src.coach.conversation_contracts import CoachConfirmation, CoachTurnInput, CoachTurnResult
from src.coach.evidence import EvidencePreferences, EvidenceSource, SourceEvidence, TurnWorkEvidence
from src.coach.journal import (
    DecisionCalibration,
    MAX_TRASH_RETENTION_DAYS,
    CoachImportConflict,
    CoachImportReceipt,
    CoachJournalAccessDenied,
    TrashCollection,
    TrashItem,
    TrashSnapshot,
)
from src.coach.journal_contracts import (
    CheckinAnswer, CheckinPreferences, CoachMorningFocus, JournalRecordKind, ManualExerciseInput, PracticeInput, PrincipleOutcomeInput, RecordHistory, RecordInput,
    RecordUpdate, RecordView, RhythmSettings, RhythmState, ThreadSummary,
)
from src.coach.keel_import import (
    MAX_KEEL_FILE_BYTES, KeelActivity, KeelImportInputError, KeelPractice, KeelPrincipleOutcome, KeelRecord, KeelThread,
)
from src.goals.repository import GoalOwnershipConflict
from src.runtime_plugins.capability_seams import CapabilityUnavailable, blocked_body
from src.runtime_plugins.coach_seam import coach_seam

_Body = TypeVar("_Body")


class _BodyDeclaration(Generic[_Body]):
    """A request body the route documents in its contract but reads itself.

    FastAPI documents ``model`` as the operation's request body (see
    ``_CoachRoute``) and never parses it. The handler receives a
    ``DeclaredBody`` and reads it with ``read()`` at the point it always did,
    after its authentication and Coach capability checks, so the media-type
    rule, the bounded streaming read and the private error codes are unchanged.
    """

    def __init__(self, model: Any, media_type: str, read: Callable[[Request], Awaitable[_Body]]) -> None:
        self.model = model
        self.media_type = media_type
        self._read = read

    async def __call__(self, request: Request) -> "DeclaredBody[_Body]":
        return DeclaredBody(self._read, request)


class DeclaredBody(Generic[_Body]):
    """The handler's handle on its declared request body; nothing is read until ``read()``."""

    def __init__(self, read: Callable[[Request], Awaitable[_Body]], request: Request) -> None:
        self._read = read
        self._request = request

    async def read(self) -> _Body:
        return await self._read(self._request)


def _body_declaration(route: APIRoute) -> _BodyDeclaration[Any] | None:
    declared = [
        dependency.call for dependency in route.dependant.dependencies
        if isinstance(dependency.call, _BodyDeclaration)
    ]
    if len(declared) > 1:
        raise RuntimeError(f"{route.path} declares more than one request body")
    return declared[0] if declared else None


def declared_body_model(route: APIRoute) -> Any | None:
    """The model a route declares through a ``DeclaredBody`` parameter, if any."""
    declaration = _body_declaration(route)
    return None if declaration is None else declaration.model


class _CoachRoute(APIRoute):
    """Documents a ``DeclaredBody`` parameter as the operation's request body (#1519).

    ``APIRoute.__init__`` builds the request handler while the route has no
    FastAPI body field, so FastAPI neither reads nor validates the body; the
    field set afterwards only feeds the OpenAPI export.
    """

    def __init__(self, path: str, endpoint: Callable[..., Any], **kwargs: Any) -> None:
        super().__init__(path, endpoint, **kwargs)
        declaration = _body_declaration(self)
        if declaration is None:
            return
        if self.body_field is not None:
            raise RuntimeError(f"{path} mixes a declared body with a FastAPI-parsed body")
        self.body_field = create_model_field(
            name="body", type_=declaration.model,
            field_info=params.Body(annotation=declaration.model, media_type=declaration.media_type),
        )
        self._documents_declared_body = True

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        if getattr(self, "_documents_declared_body", False):
            raise RuntimeError(f"{self.path}: a declared-body route must not rebuild a body-parsing handler")
        return super().get_route_handler()


router = APIRouter(prefix="/coach", route_class=_CoachRoute)


def _operator(request: Request) -> AuthenticatedOperator:
    operator = getattr(request.state, "operator", None)
    if not isinstance(operator, AuthenticatedOperator):
        raise HTTPException(status_code=401, detail={"code": "authentication_required"})
    return operator


@contextmanager
def _journal_errors():
    try:
        yield
    except CapabilityUnavailable as error:
        raise HTTPException(
            status_code=503, detail=blocked_body(error.block, authenticated=True)["detail"],
        ) from None
    except CoachJournalAccessDenied as error:
        raise HTTPException(status_code=403, detail={"code": str(error)}) from None
    except (CoachImportConflict, GoalOwnershipConflict) as error:
        code = str(error)
        status = 422 if code == "coach_keel_goal_timestamp_invalid" else 503 if code == "coach_goal_provider_unavailable" else 409
        raise HTTPException(status_code=status, detail={"code": code}) from None
    except KeelImportInputError as error:
        code = str(error)
        detail = {"code": code}
        if code == "coach_keel_standalone_export_required":
            detail["recovery"] = "Create a standalone SQLite export of the Keel journal, then select that file."
        raise HTTPException(
            status_code=413 if code == "coach_keel_file_too_large" else 422,
            detail=detail,
        ) from None


async def _keel_file(request: Request) -> bytes:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/octet-stream":
        raise HTTPException(status_code=415, detail={"code": "coach_keel_binary_file_required"})
    data = bytearray()
    async with aclosing(request.stream()) as body:
        async for chunk in body:
            if len(data) + len(chunk) > MAX_KEEL_FILE_BYTES:
                raise KeelImportInputError("coach_keel_file_too_large")
            data.extend(chunk)
    return bytes(data)


KeelFileBody = Annotated[
    DeclaredBody[bytes], Depends(_BodyDeclaration(bytes, "application/octet-stream", _keel_file)),
]


@router.post("/journal/import-keel", response_model=CoachImportReceipt)
async def import_keel(request: Request, response: Response, body: KeelFileBody) -> CoachImportReceipt:
    """Import one operator-selected stand-alone SQLite export."""
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        journal = coach_seam.journal()
        return await journal.import_keel_file(operator, await body.read())


@router.get("/journal/records/{record_id}", response_model=KeelRecord)
async def get_record(
    request: Request,
    response: Response,
    record_id: Annotated[str, Path(min_length=1, max_length=128)],
) -> KeelRecord:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        record = await coach_seam.journal().read_record(operator, record_id)
    if record is None:
        raise HTTPException(status_code=404, detail={"code": "coach_record_not_found"})
    return record


class SearchJournalBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    query: str = Field(min_length=1, max_length=512)
    limit: int = Field(default=50, ge=1, le=100)


_PrivateBody = TypeVar("_PrivateBody", bound=BaseModel)


async def _private_json(request: Request, model: type[_PrivateBody], *, limit: int) -> _PrivateBody:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(status_code=415, detail={"code": "coach_json_required"})
    data = bytearray()
    async with aclosing(request.stream()) as body:
        async for chunk in body:
            if len(data) + len(chunk) > limit:
                raise HTTPException(status_code=413, detail={"code": "coach_request_too_large"})
            data.extend(chunk)
    try:
        return model.model_validate_json(data)
    except ValidationError:
        raise HTTPException(status_code=422, detail={"code": "coach_request_invalid"}) from None


def _json_body(model: type[_PrivateBody], *, limit: int) -> Any:
    """Declare ``model`` as a private JSON request body read with at most ``limit`` bytes."""

    async def read(request: Request) -> _PrivateBody:
        return await _private_json(request, model, limit=limit)

    return Depends(_BodyDeclaration(model, "application/json", read))


class EvidenceSourceBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool


EvidenceSourceRequest = Annotated[DeclaredBody[EvidenceSourceBody], _json_body(EvidenceSourceBody, limit=1024)]
SearchJournalRequest = Annotated[DeclaredBody[SearchJournalBody], _json_body(SearchJournalBody, limit=4096)]
RecordInputRequest = Annotated[DeclaredBody[RecordInput], _json_body(RecordInput, limit=65536)]
RecordUpdateRequest = Annotated[DeclaredBody[RecordUpdate], _json_body(RecordUpdate, limit=65536)]
PracticeRequest = Annotated[DeclaredBody[PracticeInput], _json_body(PracticeInput, limit=16384)]
PrincipleOutcomeRequest = Annotated[DeclaredBody[PrincipleOutcomeInput], _json_body(PrincipleOutcomeInput, limit=16384)]
ManualExerciseRequest = Annotated[DeclaredBody[ManualExerciseInput], _json_body(ManualExerciseInput, limit=1024)]
CheckinPreferencesRequest = Annotated[DeclaredBody[CheckinPreferences], _json_body(CheckinPreferences, limit=1024)]
RhythmSettingsRequest = Annotated[DeclaredBody[RhythmSettings], _json_body(RhythmSettings, limit=4096)]
CoachConfirmationRequest = Annotated[DeclaredBody[CoachConfirmation], _json_body(CoachConfirmation, limit=512)]
CoachTurnRequest = Annotated[DeclaredBody[CoachTurnInput], _json_body(CoachTurnInput, limit=64_000)]


@router.get("/evidence/settings", response_model=EvidencePreferences)
async def get_work_evidence_settings(request: Request, response: Response) -> EvidencePreferences:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        return await coach_seam.journal().work_evidence_settings(operator)


@router.put("/evidence/settings/{source}", response_model=EvidencePreferences)
async def update_work_evidence_settings(
    request: Request, response: Response, source: EvidenceSource, body: EvidenceSourceRequest,
) -> EvidencePreferences:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        journal = coach_seam.journal()
        setting = await body.read()
        return await journal.set_work_evidence_source(operator, source, setting.enabled)


@router.get("/evidence", response_model=tuple[SourceEvidence, ...])
async def get_work_evidence(request: Request, response: Response) -> tuple[SourceEvidence, ...]:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        return await coach_seam.journal().work_evidence(operator)


@router.post("/journal/search", response_model=list[KeelRecord])
async def search_journal(request: Request, response: Response, body: SearchJournalRequest) -> list[KeelRecord]:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        journal = coach_seam.journal()
        search = await body.read()
        return await journal.search_records(operator, search.query, limit=search.limit)


class RestoreTrashBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(ge=1)


class RestoreLinkedTrashBody(RestoreTrashBody):
    recovery_id: str | None = Field(default=None, min_length=1, max_length=128)


class DeleteTrashBody(RestoreTrashBody):
    confirmed: Literal[True]


class EmptyTrashBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    confirmed: Literal[True]
    expected_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


@router.get("/journal/trash", response_model=TrashSnapshot)
async def list_trash(request: Request, response: Response) -> TrashSnapshot:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        return await coach_seam.journal().list_trash(operator)


@router.post("/journal/{collection}/{item_key}/trash", response_model=TrashItem)
async def move_to_trash(
    request: Request,
    response: Response,
    collection: TrashCollection,
    item_key: Annotated[str, Path(min_length=1, max_length=128)],
) -> TrashItem:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        item = await coach_seam.journal().move_to_trash(operator, collection, item_key)
    if item is None:
        raise HTTPException(status_code=404, detail={"code": "coach_item_not_found"})
    return item


@router.post("/journal/records/{item_key}/discard", response_model=TrashItem)
async def discard_draft(
    request: Request,
    response: Response,
    item_key: Annotated[str, Path(min_length=1, max_length=128)],
) -> TrashItem:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        item = await coach_seam.journal().move_to_trash(operator, "records", item_key, discard_draft=True)
    if item is None:
        raise HTTPException(status_code=404, detail={"code": "coach_item_not_found"})
    return item


@router.post("/journal/records/{item_key}/keep", response_model=KeelRecord)
async def keep_draft(
    request: Request,
    response: Response,
    item_key: Annotated[str, Path(min_length=1, max_length=128)],
    body: RestoreTrashBody,
) -> KeelRecord:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        record = await coach_seam.journal().keep_draft(operator, item_key, expected_revision=body.revision)
    if record is None:
        raise HTTPException(status_code=404, detail={"code": "coach_item_not_found"})
    return record


@router.post("/journal/trash/{collection}/{item_key}/restore", response_model=KeelRecord | KeelThread)
async def restore_trash(
    request: Request,
    response: Response,
    collection: TrashCollection,
    item_key: Annotated[str, Path(min_length=1, max_length=128)],
    body: RestoreLinkedTrashBody,
) -> KeelRecord | KeelThread:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        restored = await coach_seam.journal().restore_trash(
            operator, collection, item_key, revision=body.revision, recovery_id=body.recovery_id,
        )
    if restored is None:
        raise HTTPException(status_code=409, detail={"code": "coach_trash_entry_changed"})
    return restored


@router.post("/journal/trash/{collection}/{item_key}/delete", response_model=dict[str, bool])
async def delete_trash(
    request: Request,
    response: Response,
    collection: TrashCollection,
    item_key: Annotated[str, Path(min_length=1, max_length=128)],
    body: DeleteTrashBody,
) -> dict[str, bool]:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        deleted = await coach_seam.journal().delete_trashed(operator, collection, item_key, revision=body.revision)
    if not deleted:
        raise HTTPException(status_code=409, detail={"code": "coach_trash_entry_changed"})
    return {"deleted": True}


@router.post("/journal/trash/empty", response_model=dict[str, int])
async def empty_trash(request: Request, response: Response, body: EmptyTrashBody) -> dict[str, int]:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        return {"deleted_count": await coach_seam.journal().empty_trash(operator, expected_digest=body.expected_digest)}


@router.get("/journal/calibration", response_model=DecisionCalibration)
async def calibration(request: Request, response: Response) -> DecisionCalibration:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        return await coach_seam.journal().calibration(operator)


class TrashRetentionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    days: int | None = Field(ge=1, le=MAX_TRASH_RETENTION_DAYS)


@router.get("/journal/trash/retention", response_model=TrashRetentionBody)
async def get_trash_retention(request: Request, response: Response) -> TrashRetentionBody:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        return TrashRetentionBody(days=await coach_seam.journal().trash_retention(operator))


@router.put("/journal/trash/retention", response_model=TrashRetentionBody)
async def set_trash_retention(
    request: Request, response: Response, body: TrashRetentionBody,
) -> TrashRetentionBody:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        return TrashRetentionBody(days=await coach_seam.journal().set_trash_retention(operator, body.days))


@router.post("/journal/records", response_model=RecordView)
async def create_record(request: Request, response: Response, body: RecordInputRequest) -> RecordView:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        journal = coach_seam.journal()
        return await journal.create_record(operator, await body.read())


@router.get("/journal/records/{record_id}/version", response_model=RecordView)
async def read_record_version(
    request: Request,
    response: Response,
    record_id: Annotated[str, Path(min_length=1, max_length=128)],
) -> RecordView:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        view = await coach_seam.journal().record_view(operator, record_id)
    if view is None:
        raise HTTPException(status_code=404, detail={"code": "coach_record_not_found"})
    return view


@router.put("/journal/records/{record_id}", response_model=RecordView)
async def update_record(
    request: Request,
    response: Response,
    record_id: Annotated[str, Path(min_length=1, max_length=128)],
    body: RecordUpdateRequest,
) -> RecordView:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        journal = coach_seam.journal()
        view = await journal.update_record(operator, record_id, await body.read())
    if view is None:
        raise HTTPException(status_code=404, detail={"code": "coach_record_not_found"})
    return view


@router.post("/journal/records/{record_id}/practice", response_model=KeelPractice)
async def add_practice(
    request: Request,
    response: Response,
    record_id: Annotated[str, Path(min_length=1, max_length=128)],
    body: PracticeRequest,
) -> KeelPractice:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        journal = coach_seam.journal()
        return await journal.add_practice(operator, record_id, await body.read())


@router.post("/journal/records/{record_id}/outcome", response_model=KeelPrincipleOutcome)
async def add_principle_outcome(
    request: Request,
    response: Response,
    record_id: Annotated[str, Path(min_length=1, max_length=128)],
    body: PrincipleOutcomeRequest,
) -> KeelPrincipleOutcome:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        journal = coach_seam.journal()
        return await journal.add_principle_outcome(operator, record_id, await body.read())


@router.get("/journal/activity", response_model=list[KeelActivity])
async def activity_between(request: Request, response: Response, start: date, end: date) -> list[KeelActivity]:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        return await coach_seam.journal().activity_between(operator, start, end)


@router.post("/journal/activity", response_model=KeelActivity)
async def mark_exercise_done(request: Request, response: Response, body: ManualExerciseRequest) -> KeelActivity:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        journal = coach_seam.journal()
        return await journal.mark_exercise_done(operator, await body.read())


@router.get("/journal/checkins/preferences", response_model=CheckinPreferences)
async def get_checkin_preferences(request: Request, response: Response) -> CheckinPreferences:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        return await coach_seam.journal().checkin_preferences(operator)


@router.put("/journal/checkins/preferences", response_model=CheckinPreferences)
async def set_checkin_preferences(
    request: Request, response: Response, body: CheckinPreferencesRequest,
) -> CheckinPreferences:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        journal = coach_seam.journal()
        return await journal.set_checkin_preferences(operator, await body.read())


@router.get("/journal/checkins/{kind}/answer", response_model=CheckinAnswer)
async def get_checkin_answer(kind: CheckinKind, request: Request, response: Response) -> CheckinAnswer:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        return await coach_seam.journal().checkin_answer(operator, kind)


@router.post("/journal/checkins/{kind}/answer", response_model=CheckinAnswer)
async def record_checkin_answer(kind: CheckinKind, request: Request, response: Response) -> CheckinAnswer:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        return await coach_seam.journal().checkin_answer(operator, kind, record=True)


@router.get("/journal/checkins/morning/focus", response_model=CoachMorningFocus | None)
async def morning_focus(request: Request, response: Response) -> CoachMorningFocus | None:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        return await coach_seam.journal().morning_focus(operator)


@router.get("/journal/rhythm", response_model=RhythmState)
async def get_rhythm(request: Request, response: Response) -> RhythmState:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        return await coach_seam.journal().rhythm(operator)


@router.put("/journal/rhythm", response_model=RhythmState)
async def set_rhythm(request: Request, response: Response, body: RhythmSettingsRequest) -> RhythmState:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        journal = coach_seam.journal()
        return await journal.set_rhythm(operator, await body.read())


@router.get("/journal/records", response_model=list[RecordView])
async def list_records(
    request: Request,
    response: Response,
    kind: JournalRecordKind | None = None,
    drafts_only: bool = False,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
) -> list[RecordView]:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        return await coach_seam.journal().list_records(operator, kind=kind, drafts_only=drafts_only, limit=limit)


@router.get("/journal/records/{record_id}/history", response_model=RecordHistory)
async def read_record_history(
    request: Request,
    response: Response,
    record_id: Annotated[str, Path(min_length=1, max_length=128)],
) -> RecordHistory:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        history = await coach_seam.journal().record_history(operator, record_id)
    if history is None:
        raise HTTPException(status_code=404, detail={"code": "coach_record_not_found"})
    return history


@router.get("/journal/threads", response_model=list[ThreadSummary])
async def list_threads(
    request: Request,
    response: Response,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
) -> list[ThreadSummary]:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        return await coach_seam.journal().list_threads(operator, limit=limit)


class CoachThreadRead(KeelThread):
    work_evidence: dict[str, TurnWorkEvidence] = Field(default_factory=dict)


# The thread revision a composer needs travels in a response header; declaring
# it here puts its name and type in the generated client (#1519).
THREAD_REVISION_HEADER = "X-Coach-Thread-Revision"


@router.get(
    "/journal/threads/{thread_id}", response_model=CoachThreadRead,
    responses={200: {"headers": {THREAD_REVISION_HEADER: {
        "description": "The thread revision the next conversation turn must expect.",
        "schema": {"type": "integer"},
    }}}},
)
async def read_thread(
    request: Request,
    response: Response,
    thread_id: Annotated[str, Path(min_length=1, max_length=128)],
) -> CoachThreadRead:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        view = await coach_seam.journal().thread_view(operator, thread_id, include_work_evidence=True)
    if view is None:
        raise HTTPException(status_code=404, detail={"code": "coach_thread_not_found"})
    response.headers[THREAD_REVISION_HEADER] = str(view.revision)
    return CoachThreadRead(**view.thread.model_dump(), work_evidence=view.work_evidence or {})


@router.post("/conversation/proposals/{proposal_id}/confirm", response_model=RecordView)
async def confirm_conversation_proposal(
    request: Request,
    response: Response,
    proposal_id: Annotated[str, Path(min_length=1, max_length=128)],
    body: CoachConfirmationRequest,
) -> RecordView:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        journal = coach_seam.journal()
        confirmation = await body.read()
        return await journal.confirm_proposal(operator, proposal_id, confirmation.confirmation_digest)


@router.get("/conversation/status", response_model=CoachConversationStatus)
async def get_conversation_status(request: Request, response: Response) -> CoachConversationStatus:
    from src.coach.conversation import conversation_status

    _operator(request)
    response.headers["Cache-Control"] = "no-store"
    return await conversation_status()


@router.post("/conversation/turns", response_model=CoachTurnResult)
async def start_conversation_turn(request: Request, response: Response, body: CoachTurnRequest) -> CoachTurnResult:
    from src.coach.conversation import run_conversation
    from src.model_fabric.gpu_admission import GpuAdmissionError
    from src.model_fabric.own_server_endpoint import OwnServerError
    from src.runtime_plugins.agent_turns import TurnBlocked
    from src.workflows.inference_accounting import InferenceAccountingError

    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        coach_seam.journal()
        command = await body.read()
        try:
            return await run_conversation(operator, command)
        except TurnBlocked as error:
            raise HTTPException(status_code=503, detail={"code": error.reason_code}) from None
        except (OwnServerError, GpuAdmissionError, InferenceAccountingError) as error:
            raise HTTPException(status_code=503, detail={"code": error.code}) from None
        except AuthFailure as error:
            raise HTTPException(status_code=401, detail={"code": error.code}) from None
