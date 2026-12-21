"""Routine error and Pydantic request contracts extracted from ``routines.py`` (#1520)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

_ROUTINE_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,79}$"


class RoutineError(ValueError):
    def __init__(self, code: str, message: str | None = None, *, status_code: int = 409) -> None:
        self.code = code
        self.status_code = status_code
        super().__init__(message or code)


class RoutineFromRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_watch_job_id: str = Field(min_length=1, max_length=256)
    source_packet_id: str = Field(min_length=1, max_length=256)
    source_m3_job_id: str = Field(min_length=1, max_length=256)
    name: str = Field(min_length=1, max_length=80, pattern=_ROUTINE_NAME_PATTERN)


class RoutineFromBoardPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_task_id: str = Field(min_length=1, max_length=256)
    action_task_id: str = Field(min_length=1, max_length=256)
    expected_source_revision: int = Field(ge=1)
    expected_action_revision: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=80, pattern=_ROUTINE_NAME_PATTERN)
    idempotency_key: str = Field(min_length=1, max_length=256)


class RoutineFromBoardCreateRequest(RoutineFromBoardPreviewRequest):
    preview_digest: str = Field(min_length=64, max_length=64)


class RoutineVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_watch_job_id: str = Field(min_length=1, max_length=256)
    source_packet_id: str = Field(min_length=1, max_length=256)
    source_m3_job_id: str = Field(min_length=1, max_length=256)
    name: str = Field(min_length=1, max_length=80, pattern=_ROUTINE_NAME_PATTERN)
    expected_routine_revision: int = Field(ge=1)


class RoutineInstallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)
    expected_routine_revision: int = Field(ge=1)
    approval_id: str = Field(min_length=1, max_length=256)


class RoutineActivateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)
    expected_routine_revision: int = Field(ge=1)


class RoutinePackageRequest(BaseModel):
    """Server derives every package identity and content from this selector."""

    model_config = ConfigDict(extra="forbid")

    expected_routine_revision: int = Field(ge=1)


class RoutinePackageActivationRequest(RoutinePackageRequest):
    approval_id: str = Field(min_length=1, max_length=256)


class RoutinePackageDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_routine_revision: int = Field(ge=1)
    decision: str = Field(pattern=r"^(approved|denied)$")


class RoutineInvokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)
    expected_routine_revision: int = Field(ge=1)
    goal_id: str = Field(min_length=1, max_length=256)
    expected_goal_revision: int = Field(ge=1)
    source_watch_id: str = Field(min_length=1, max_length=256)
    expected_watch_revision: int = Field(ge=1)
    invocation_uuid: str = Field(min_length=1, max_length=80)


class RoutineExecuteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_id: str = Field(min_length=1, max_length=256)
    expected_routine_revision: int = Field(ge=1)


class RoutinePublicationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=160)
    body: str = Field(min_length=1, max_length=32_000)


class RoutineRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_routine_revision: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=500)


class RoutineRollbackRequest(RoutineRevisionRequest):
    target_version: int = Field(ge=1)


class RoutineRecoverRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


__all__ = [
    "_ROUTINE_NAME_PATTERN",
    "RoutineActivateRequest",
    "RoutineError",
    "RoutineExecuteRequest",
    "RoutineFromBoardCreateRequest",
    "RoutineFromBoardPreviewRequest",
    "RoutineFromRunRequest",
    "RoutineInstallRequest",
    "RoutineInvokeRequest",
    "RoutinePackageActivationRequest",
    "RoutinePackageDecisionRequest",
    "RoutinePackageRequest",
    "RoutinePublicationRequest",
    "RoutineRecoverRequest",
    "RoutineRevisionRequest",
    "RoutineRollbackRequest",
    "RoutineVersionRequest",
]
