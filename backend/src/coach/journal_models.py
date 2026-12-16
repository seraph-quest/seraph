"""Private Coach journal row models."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


KeelRecordKind = Literal["pain", "issue", "principle", "decision", "goal", "self_image", "win"]
KeelIdentity = Annotated[str, Field(min_length=1)]


class _KeelRow(BaseModel):
    # Values can contain private text. Validation errors describe the position
    # and type of a failure without including the value in their text.
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


class KeelThread(_KeelRow):
    id: KeelIdentity
    title: str
    messages: str
    created_at: int
    updated_at: int
    mode: str | None = None
    about_record: str | None = None
    deleted_at: int | None = None


class KeelRecord(_KeelRow):
    id: KeelIdentity
    type: KeelRecordKind
    title: str
    status: str
    # Keep the original JSON text, including keys Seraph does not interpret.
    data: str
    confirmed: Literal[0, 1]
    thread_id: str | None
    due_at: int | None
    created_at: int
    updated_at: int
    deleted_at: int | None = None


class KeelPrincipleOutcome(_KeelRow):
    id: KeelIdentity
    principle_id: KeelIdentity
    worked: Literal[0, 1]
    note: str | None
    thread_id: str | None
    created_at: int


class KeelPractice(_KeelRow):
    id: KeelIdentity
    record_id: KeelIdentity
    kind: Literal["rehearsal", "evidence"]
    note: str | None
    thread_id: str | None
    created_at: int


class KeelActivity(_KeelRow):
    id: KeelIdentity
    exercise: str
    day: str
    at: int
    record_id: str | None
    thread_id: str | None


class KeelSetting(_KeelRow):
    key: KeelIdentity
    value: str
