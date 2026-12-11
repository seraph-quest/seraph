"""Authenticated HTTP projection of the selected Cordis Coach journal."""

from contextlib import aclosing, contextmanager
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Request, Response

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.auth.service import AuthenticatedOperator
from src.coach.journal import (
    CoachImportConflict,
    CoachImportReceipt,
    CoachJournalAccessDenied,
)
from src.coach.keel_import import MAX_KEEL_FILE_BYTES, KeelImportInputError, KeelRecord
from src.goals.repository import GoalOwnershipConflict
from src.runtime_plugins.capability_seams import CapabilityUnavailable, blocked_body
from src.runtime_plugins.coach_seam import coach_seam

router = APIRouter(prefix="/coach")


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


@router.post("/journal/import-keel")
async def import_keel(request: Request, response: Response) -> CoachImportReceipt:
    """Import one operator-selected stand-alone SQLite export."""
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        journal = coach_seam.journal()
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/octet-stream":
            raise HTTPException(status_code=415, detail={"code": "coach_keel_binary_file_required"})
        data = bytearray()
        async with aclosing(request.stream()) as body:
            async for chunk in body:
                if len(data) + len(chunk) > MAX_KEEL_FILE_BYTES:
                    raise KeelImportInputError("coach_keel_file_too_large")
                data.extend(chunk)
        return await journal.import_keel_file(operator, bytes(data))


@router.get("/journal/records/{record_id}")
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


@router.post("/journal/search")
async def search_journal(request: Request, response: Response) -> list[KeelRecord]:
    operator = _operator(request)
    response.headers["Cache-Control"] = "no-store"
    with _journal_errors():
        journal = coach_seam.journal()
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise HTTPException(status_code=415, detail={"code": "coach_search_json_required"})
        data = bytearray()
        async with aclosing(request.stream()) as body:
            async for chunk in body:
                if len(data) + len(chunk) > 4096:
                    raise HTTPException(status_code=413, detail={"code": "coach_search_request_too_large"})
                data.extend(chunk)
        try:
            search = SearchJournalBody.model_validate_json(data)
        except ValidationError:
            raise HTTPException(status_code=422, detail={"code": "coach_search_request_invalid"}) from None
        return await journal.search_records(operator, search.query, limit=search.limit)
