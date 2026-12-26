import asyncio
import logging
import re

from fastapi import APIRouter, HTTPException, Query, Request, Response
from sqlalchemy.exc import SQLAlchemyError
from pydantic import BaseModel, Field

from src.agent.context_window import ContextTurnBlock, build_structured_context_window
from src.agent.self_context import FoldedSpan, SessionContextGraph, unfold_span
from src.agent.session import (
    SessionOwnerMismatchError,
    SessionNotFoundError,
    session_manager,
)
from src.conversation.task_context import ContinueTaskRequest
from src.db.engine import get_session
from src.vault.redaction import (
    load_readonly_redaction_values,
    redact_text_with_values,
)
from src.work_board.repository import BoardError
from src.auth.service import AuthFailure

logger = logging.getLogger(__name__)

router = APIRouter()


def _continuity_service(request):
    service = getattr(request.app.state, "task_continuity", None)
    if service is None:
        raise HTTPException(status_code=503, detail={"code": "task_continuity_unavailable"})
    return service


@router.get("/sessions/task-context/{task_id}")
async def read_task_context(task_id: str, request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    operator, _ = _require_operator_owner(request)
    try:
        async with get_session() as db:
            return await _continuity_service(request).packet(db, operator, task_id)
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.message}) from exc
    except AuthFailure as exc:
        raise HTTPException(status_code=401, detail={"code": exc.code}) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail={"code": "task_context_storage_unavailable"}) from exc


@router.post("/sessions/continue-task")
async def continue_task(body: ContinueTaskRequest, request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    operator, _ = _require_operator_owner(request)
    try:
        async with get_session() as db:
            return await _continuity_service(request).continue_task(db, operator, body)
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.message}) from exc
    except AuthFailure as exc:
        raise HTTPException(status_code=401, detail={"code": exc.code}) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail={"code": "task_context_storage_unavailable"}) from exc


class SessionUpdate(BaseModel):
    title: str = Field(..., min_length=1)


_MAX_CONTEXT_PREVIEW_BLOCKS = 50
_MAX_BLOCK_PREVIEW_CHARS = 320


class SessionContextStateResponse(BaseModel):
    session_id: str
    token_budget: int
    estimated_tokens: int
    active_turn_count: int
    folded_turn_count: int
    total_turn_count: int
    within_budget: bool
    graph: SessionContextGraph
    folded_spans: list[FoldedSpan]
    blocks: list[ContextTurnBlock]


class UnfoldedSpanTurn(BaseModel):
    turn_index: int
    message_id: str | None = None
    role: str
    content: str
    created_at: str | None = None
    tool_used: str | None = None


class SessionContextSpanUnfoldResponse(BaseModel):
    session_id: str
    span_id: str
    turn_count: int
    turns: list[UnfoldedSpanTurn]


_SPAN_ID_RANGE_RE = re.compile(r"^span:(\d+)-(\d+):[0-9a-f]{12}$")


def _require_operator_owner(request: Request) -> tuple[object, str]:
    """Return the authenticated operator and canonical principal binding."""
    operator = getattr(request.state, "operator", None)
    owner_principal_id = getattr(getattr(operator, "principal", None), "principal_id", None)
    if not operator or not owner_principal_id:
        raise HTTPException(status_code=401, detail={"code": "authentication_required"})
    return operator, str(owner_principal_id)


@router.get("/sessions")
async def list_sessions(request: Request):
    """List sessions owned by the authenticated principal."""
    _, owner_principal_id = _require_operator_owner(request)
    return await session_manager.list_sessions(owner_principal_id=owner_principal_id)


@router.get("/sessions/search")
async def search_sessions(
    request: Request,
    q: str = Query(..., min_length=1),
    limit: int = Query(default=5, ge=1, le=20),
    exclude_session_id: str | None = Query(default=None),
):
    """Search prior sessions by title and message content."""
    normalized_query = q.strip()
    if not normalized_query:
        raise HTTPException(status_code=422, detail="Search query must not be empty.")
    _, owner_principal_id = _require_operator_owner(request)
    return await session_manager.search_sessions(
        normalized_query,
        limit=limit,
        exclude_session_id=exclude_session_id,
        owner_principal_id=owner_principal_id,
    )


@router.get("/sessions/{session_id}/messages")
async def get_session_messages(
    session_id: str,
    request: Request,
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
):
    """Get paginated message history for a session."""
    _, owner_principal_id = _require_operator_owner(request)
    try:
        await session_manager.get_for_ingress(
            session_id,
            owner_principal_id=owner_principal_id,
        )
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Session not found") from exc
    except SessionOwnerMismatchError as exc:
        raise HTTPException(
            status_code=403,
            detail={"code": "chat_session_owner_forbidden", "session_id": exc.session_id},
        ) from exc
    return await session_manager.get_messages(session_id, limit=limit, offset=offset)


@router.get("/sessions/{session_id}/todos")
async def get_session_todos(session_id: str, request: Request):
    """Get the persisted todo list for a session."""
    _, owner_principal_id = _require_operator_owner(request)
    try:
        await session_manager.get_for_ingress(
            session_id,
            owner_principal_id=owner_principal_id,
        )
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Session not found") from exc
    except SessionOwnerMismatchError as exc:
        raise HTTPException(
            status_code=403,
            detail={"code": "session_owner_forbidden", "session_id": exc.session_id},
        ) from exc
    return await session_manager.get_todos(session_id)


_CONTEXT_STATE_ALLOWED_ROLES = frozenset({"user", "assistant", "tool", "tool_call", "tool_result"})


@router.get(
    "/sessions/{session_id}/context-state",
    response_model=SessionContextStateResponse,
)
async def get_session_context_state(
    session_id: str,
    request: Request,
    response: Response,
    token_budget: int | None = Query(default=None, ge=128, le=2_000_000),
):
    """Inspect deterministic Self-Context state (graph, folded spans, structured blocks) for a session."""
    response.headers["Cache-Control"] = "no-store"
    operator, owner_principal_id = _require_operator_owner(request)
    operator_session_id = str(getattr(operator, "session_id", "") or "").strip() or None
    try:
        await session_manager.get_for_ingress(
            session_id,
            owner_principal_id=owner_principal_id,
        )
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Session not found") from exc
    except SessionOwnerMismatchError as exc:
        raise HTTPException(
            status_code=403,
            detail={"code": "session_owner_forbidden", "session_id": exc.session_id},
        ) from exc

    raw_messages = await session_manager.get_messages(
        session_id,
        limit=200,
        offset=0,
        newest_first=True,
    )
    filtered_messages = [
        msg
        for msg in raw_messages
        if str(msg.get("role") or "").lower() in _CONTEXT_STATE_ALLOWED_ROLES
        and (msg.get("owner_principal_id") is None or msg.get("owner_principal_id") == owner_principal_id)
        and (
            operator_session_id is None
            or msg.get("operator_session_id") is None
            or msg.get("operator_session_id") == operator_session_id
        )
    ]
    async with get_session() as db:
        secret_values = await load_readonly_redaction_values(db)

    def _redact_and_build() -> tuple[SessionContextStateResponse, None]:
        redacted_messages = [
            {
                **msg,
                "content": redact_text_with_values(
                    str(msg.get("content") or ""),
                    secret_values,
                    fail_closed=True,
                ),
            }
            for msg in filtered_messages
        ]
        structured = build_structured_context_window(
            redacted_messages,
            token_budget=token_budget,
            session_id=session_id,
            use_llm_summary=False,
        )
        preview_blocks = [
            block.model_copy(
                update={
                    "content": (
                        block.content[: _MAX_BLOCK_PREVIEW_CHARS - 3].rstrip() + "..."
                        if len(block.content) > _MAX_BLOCK_PREVIEW_CHARS
                        else block.content
                    )
                }
            )
            for block in structured.blocks[:_MAX_CONTEXT_PREVIEW_BLOCKS]
        ]
        return (
            SessionContextStateResponse(
                session_id=session_id,
                token_budget=structured.budget.budget_tokens,
                estimated_tokens=structured.budget.estimated_tokens,
                active_turn_count=structured.budget.active_turn_count,
                folded_turn_count=structured.budget.folded_turn_count,
                total_turn_count=structured.budget.total_turn_count,
                within_budget=structured.budget.within_budget,
                graph=structured.graph,
                folded_spans=structured.folded_spans,
                blocks=preview_blocks,
            ),
            None,
        )

    payload, _ = await asyncio.to_thread(_redact_and_build)
    return payload


@router.get(
    "/sessions/{session_id}/context-spans/{span_id}",
    response_model=SessionContextSpanUnfoldResponse,
)
async def get_session_context_span(
    session_id: str,
    span_id: str,
    request: Request,
    response: Response,
):
    """Losslessly unfold a single folded span with owner enforcement and secret redaction."""
    response.headers["Cache-Control"] = "no-store"
    operator, owner_principal_id = _require_operator_owner(request)
    operator_session_id = str(getattr(operator, "session_id", "") or "").strip() or None
    try:
        await session_manager.get_for_ingress(
            session_id,
            owner_principal_id=owner_principal_id,
        )
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Session not found") from exc
    except SessionOwnerMismatchError as exc:
        raise HTTPException(
            status_code=403,
            detail={"code": "session_owner_forbidden", "session_id": exc.session_id},
        ) from exc

    raw_messages = await session_manager.get_messages(
        session_id,
        limit=200,
        offset=0,
        newest_first=True,
    )
    filtered_messages = [
        msg
        for msg in raw_messages
        if str(msg.get("role") or "").lower() in _CONTEXT_STATE_ALLOWED_ROLES
        and (msg.get("owner_principal_id") is None or msg.get("owner_principal_id") == owner_principal_id)
        and (
            operator_session_id is None
            or msg.get("operator_session_id") is None
            or msg.get("operator_session_id") == operator_session_id
        )
    ]
    async with get_session() as db:
        secret_values = await load_readonly_redaction_values(db)

    def _redact_field(value: object) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        if not cleaned:
            return None
        return redact_text_with_values(cleaned, secret_values, fail_closed=True)

    def _redact_and_unfold() -> SessionContextSpanUnfoldResponse | None:
        redacted_messages = [
            {
                **msg,
                "content": redact_text_with_values(
                    str(msg.get("content") or ""),
                    secret_values,
                    fail_closed=True,
                ),
            }
            for msg in filtered_messages
        ]
        try:
            recovered = unfold_span(redacted_messages, span_id)
        except KeyError:
            return None
        match = _SPAN_ID_RANGE_RE.match(span_id)
        start_index = int(match.group(1)) if match else 0
        turns = [
            UnfoldedSpanTurn(
                turn_index=start_index + offset,
                message_id=_redact_field(msg.get("id")),
                role=redact_text_with_values(
                    str(msg.get("role") or "unknown"),
                    secret_values,
                    fail_closed=True,
                ),
                content=redact_text_with_values(
                    str(msg.get("content") or ""),
                    secret_values,
                    fail_closed=True,
                ),
                created_at=_redact_field(msg.get("created_at")),
                tool_used=_redact_field(msg.get("tool_used")),
            )
            for offset, msg in enumerate(recovered)
        ]
        return SessionContextSpanUnfoldResponse(
            session_id=session_id,
            span_id=span_id,
            turn_count=len(turns),
            turns=turns,
        )

    result = await asyncio.to_thread(_redact_and_unfold)
    if result is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "context_span_not_found", "message": "Folded context span not found or invalid."},
        )
    return result


@router.patch("/sessions/{session_id}")
async def update_session(session_id: str, body: SessionUpdate, request: Request):
    """Update session title."""
    _, owner_principal_id = _require_operator_owner(request)
    try:
        await session_manager.get_for_ingress(
            session_id,
            owner_principal_id=owner_principal_id,
        )
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Session not found") from exc
    except SessionOwnerMismatchError as exc:
        raise HTTPException(
            status_code=403,
            detail={"code": "session_owner_forbidden", "session_id": exc.session_id},
        ) from exc
    success = await session_manager.update_title(
        session_id,
        body.title,
        owner_principal_id=owner_principal_id,
    )
    if not success:
        raise HTTPException(status_code=404, detail="Session not found")
    return {"status": "ok"}


@router.post("/sessions/{session_id}/generate-title")
async def generate_session_title(session_id: str, request: Request):
    """Generate a short title for a session using LLM."""
    _, owner_principal_id = _require_operator_owner(request)
    try:
        session = await session_manager.get_for_ingress(
            session_id,
            owner_principal_id=owner_principal_id,
        )
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Session not found") from exc
    except SessionOwnerMismatchError as exc:
        raise HTTPException(
            status_code=403,
            detail={"code": "session_owner_forbidden", "session_id": exc.session_id},
        ) from exc
    title = await session_manager.generate_title(
        session_id,
        owner_principal_id=owner_principal_id,
    )
    return {"title": title or session.title}


@router.delete("/sessions/{session_id}")
async def delete_session(session_id: str, request: Request):
    """Delete a session and its messages."""
    _, owner_principal_id = _require_operator_owner(request)
    try:
        await session_manager.get_for_ingress(
            session_id,
            owner_principal_id=owner_principal_id,
        )
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Session not found") from exc
    except SessionOwnerMismatchError as exc:
        raise HTTPException(
            status_code=403,
            detail={"code": "session_owner_forbidden", "session_id": exc.session_id},
        ) from exc
    success = await session_manager.delete(
        session_id,
        owner_principal_id=owner_principal_id,
    )
    if not success:
        raise HTTPException(status_code=404, detail="Session not found")
    return {"status": "ok"}
