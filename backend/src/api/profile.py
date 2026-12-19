from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from src.auth.coach_phone import CoachPhoneOperator
from src.auth.service import require_authenticated_operator
from src.profile.onboarding_progress import (
    FirstResultProgress,
    load_progress,
    save_progress,
    open_verified_result,
    record_setup_skip,
    prepare_starter,
)

from src.db.engine import get_session as get_db
from src.profile.service import (
    COMMUNICATION_STYLE_SECTION,
    COMMUNICATION_TONE_PRESET_TEXTS,
    CommunicationTonePreset,
    SoulRevisionConflictError,
    get_or_create_profile,
    get_profile_snapshot,
    mark_onboarding_complete,
    reset_onboarding,
    update_profile_soul_section_cas,
)

router = APIRouter()


class CommunicationToneUpdateRequest(BaseModel):
    preset: CommunicationTonePreset
    expected_revision: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.post("/user/onboarding/starter")
async def prepare_first_result_starter(request: Request, body: FirstResultProgress):
    return await prepare_starter(request, body)


@router.get("/user/onboarding/progress")
async def get_first_result_progress(request: Request):
    return await load_progress(request)


@router.put("/user/onboarding/progress")
async def update_first_result_progress(request: Request, body: FirstResultProgress):
    return await save_progress(request, body)


@router.post("/user/onboarding/result/{task_id}/open")
async def get_first_result(request: Request, task_id: str):
    return await open_verified_result(request, task_id)


@router.get("/user/profile")
async def get_profile():
    """Get user profile, onboarding status, and structured soul projection."""
    return await get_profile_snapshot()


@router.put("/user/profile/tone")
async def update_profile_tone(
    body: CommunicationToneUpdateRequest,
    request: Request,
    response: Response,
):
    """Save the user's selected communication-style preset via strict CAS."""
    operator = require_authenticated_operator(request)
    if isinstance(operator, CoachPhoneOperator):
        raise HTTPException(
            status_code=403,
            detail={"code": "operator_console_required"},
            headers={"Cache-Control": "no-store"},
        )
    response.headers["Cache-Control"] = "no-store"
    preset_text = COMMUNICATION_TONE_PRESET_TEXTS[body.preset]
    try:
        return await update_profile_soul_section_cas(
            COMMUNICATION_STYLE_SECTION,
            preset_text,
            body.expected_revision,
        )
    except SoulRevisionConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "revision_conflict",
                "message": "Profile changed elsewhere. Reload and try again.",
                "current_revision": exc.current_revision,
            },
            headers={"Cache-Control": "no-store"},
        ) from exc


@router.post("/user/onboarding/skip")
async def skip_onboarding(request: Request):
    """Skip onboarding and unlock the full agent."""
    await record_setup_skip(request)
    await mark_onboarding_complete()
    return {"status": "ok", "onboarding_completed": True}


@router.post("/user/onboarding/restart")
async def restart_onboarding():
    """Restart onboarding from scratch."""
    await reset_onboarding()
    return {"status": "ok", "onboarding_completed": False}


__all__ = [
    "get_db",
    "get_or_create_profile",
    "get_profile_snapshot",
    "mark_onboarding_complete",
    "reset_onboarding",
    "router",
]
